"""Root floor step-down: ledger-ended CI job dirs on `/` with stepped age gates.

Decision record: docs/adr/node_disk_retention_adr.md, section "Root floor on its own device". Read-only: it proposes
candidates and the planner's gate decides whether a path is protected, in use or held by a running ledger job.

While `/` stays under its floor after every normal rule, the step-down groups ledger rows by the direct child
directory of a CI job root (`ci_job_roots`, `ci_scratch_roots`) and looks at that child at the first step gate (3 days,
then 1 day) when

- it lies on the floor's filesystem;
- the job ledger names it (a `where`, `where_fs` or `workdir` at or below it), every job id that names it has
  ended (`end` or `refused`), and the newest of those end rows is older than the step gate;
- its newest write is older than the step gate and it was not read for the policy's idle window;
- it is not tied to an open PR: a PR number in its name or in the `what` of a job naming it is kept while that
  PR is open, and every PR-tied dir is kept while open PRs are unknown. The repository comes from the `repo` field of
  the ledger row or from the text itself (`<repo>-pr12`, `owner/name#12`); without a repository the feed covers, the
  number matches a PR of any repository.

Within such a child only the allow-listed dirs below are candidates. Dirs the ledger never names (owner unknown) are
never candidates here. Oldest dirs go first, and the step stops as soon as the shortfall is covered.

Source custody is an allow-list (docs/adr/node_disk_retention_adr.md, "Source custody for CI job dirs", amendment
0.11.3). The only candidates are existing directories that a ledger row names exactly (normalized, case-sensitive,
reached through no link, below a configured root and not a configured root) and that hold custody of their own: a Git
work tree or bare repository at that path, or a lock file beside its manifest at that path's top. A named dir that has
a named path below it which does not qualify is not a candidate either. Custody is never inferred upward: everything
else under the root (the child dir itself when no row names it, siblings, loose files, vanished, differently cased or
file paths) is kept and reported as an owner notice. Git work kept nowhere else, or custody that cannot be observed,
keeps the dir without a notice.
"""

from __future__ import annotations

import posixpath
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from node_retention.application.unobserved import unobserved_skip
from node_retention.config import Settings
from node_retention.domain.errors import IncompleteTreeError, SourceCustodyUnknownError
from node_retention.domain.models import Candidate, Category, OwnerNotice, Skipped
from node_retention.domain.rules import FINISHED_EVENTS, OpenPrs, is_within, pr_refs

if TYPE_CHECKING:
    from node_retention.application.planning import Ports

DAY = 86400.0
_PATH_FIELDS = ("where_fs", "where", "workdir")

# gate(path, category, min_age_s, reason, idle_s) -> Candidate | None; records its own skip reason.
Gate = Callable[[str, Category, float, str, float | None], Candidate | None]


def _ts(value: object) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC).timestamp()
    except ValueError:
        return None


class JobDirHistory:
    """What the ledger says about each child dir of the job roots: job ids, their last rows and texts."""

    def __init__(self, rows: list[dict[str, object]], roots: list[str]) -> None:
        self.last: dict[str, dict[str, object]] = {}
        self.ids_of: dict[str, set[str]] = {}
        self.texts_of: dict[str, list[tuple[str, str | None]]] = {}  # `what` and the row's `repo`
        self.paths_of: dict[str, set[str]] = {}  # every path a row names at or below each child, normalized
        for row in rows:
            job_id = row.get("id")
            if not isinstance(job_id, str) or not job_id or row.get("event") == "note":
                continue
            self.last[job_id] = row
            for name in _PATH_FIELDS:
                value = row.get(name)
                if not isinstance(value, str) or not value.startswith("/"):
                    continue
                child = _child_of(posixpath.normpath(value), roots)
                if child is None:
                    continue
                self.ids_of.setdefault(child, set()).add(job_id)
                self.paths_of.setdefault(child, set()).add(posixpath.normpath(value))
                what = row.get("what")
                if isinstance(what, str):
                    repo = row.get("repo")
                    self.texts_of.setdefault(child, []).append((what, repo if isinstance(repo, str) else None))

    def owner_of(self, child: str) -> str:
        """`who` of the newest ledger row naming `child`, or `unknown`."""
        newest, who = -1.0, "unknown"
        for job_id in self.ids_of.get(child, ()):
            row = self.last[job_id]
            ts = _ts(row.get("ts")) or 0.0
            if isinstance(row.get("who"), str) and row["who"] and ts >= newest:
                newest, who = ts, row["who"]
        return who

    def ended_at(self, child: str) -> float | None:
        """Newest end time of the jobs naming `child`, or None when one of them has not ended (or none names it)."""
        ids = self.ids_of.get(child)
        if not ids:
            return None
        newest = 0.0
        for job_id in ids:
            row = self.last[job_id]
            if row.get("event") not in FINISHED_EVENTS:
                return None
            ts = _ts(row.get("ts"))
            if ts is None:
                return None
            newest = max(newest, ts)
        return newest


def _below(path: str, base: str) -> bool:
    return path != base and path.startswith(base.rstrip("/") + "/")


def _child_of(path: str, roots: list[str]) -> str | None:
    """The direct child of the deepest root that holds `path` (strictly below it), else None."""
    best = None
    for root in roots:
        if path != root and is_within(path, root) and (best is None or len(root) > len(best)):
            best = root
    if best is None:
        return None
    first = path[len(best.rstrip("/")) + 1 :].split("/", 1)[0]
    return f"{best.rstrip('/')}/{first}"


class FloorStepDown:
    def __init__(
        self,
        settings: Settings,
        ports: Ports,
        gate: Gate,
        now: float,
        skipped: list[Skipped],
        notices: list[OwnerNotice],
    ) -> None:
        self._s = settings
        self._skipped = skipped
        self._notices = notices
        # Verdict of the custody checks per dir: the 1-day step revisits dirs the 3-day step kept, and must neither
        # walk them again nor replace the real reason with an idle-window one.
        self._kept: dict[str, Skipped] = {}
        self._picks: dict[str, list[str]] = {}  # allow-listed paths per child, judged once
        self._p = ports
        self._gate = gate
        self._now = now

    def _roots(self) -> list[str]:
        # A scratch root that is a kept store (the evidence store) holds products with their own retention, not
        # job dirs; a job root such as `jra` is a real parent of job dirs.
        keep = self._s.ci_job_keep_names
        scratch = (r for r in self._s.ci_scratch_roots if r.name not in keep)
        return [r.as_posix() for r in (*self._s.ci_job_roots, *scratch)]

    def _reserved(self) -> set[str]:
        """Configured roots and caches: never a job dir, even when a ledger row names a path inside one."""
        s = self._s
        paths = (
            s.home,
            s.ci_root,
            s.ci_root / "jra",
            s.tmp_root,
            s.shm_jobs_root,
            *s.cache_roots,
            *s.cache_units,
            *s.stale_file_units,
            *s.ci_scratch_roots,
            *s.pytest_scratch_roots,
            *s.ci_job_roots,
        )
        return {p.as_posix() for p in paths}

    def candidates(self, shortfall: int, already: Callable[[str], bool]) -> tuple[list[Candidate], float | None]:
        """Candidates that cover `shortfall` bytes on `/`, and the smallest step gate used (None if none)."""
        s, p = self._s, self._p
        roots = self._roots()
        if not roots or shortfall <= 0:
            return [], None
        history = JobDirHistory(p.jobs.rows(), roots)
        open_prs = p.prs.open_prs()
        reserved = self._reserved()
        root_dev = p.fs.device(s.root_mount.as_posix())
        base_days = min(s.ci_scratch_days, s.evidence_days)
        chosen: list[Candidate] = []
        gained = 0
        used_step: float | None = None
        for days in sorted((d for d in s.floor_step_days if d < base_days), reverse=True):
            gate_s = days * DAY
            pool: list[tuple[float, str]] = []
            for child in history.ids_of:
                if child in reserved or PurePosixPath(child).name in s.ci_job_keep_names:
                    continue
                if already(child) or any(c.path == child for c in chosen):
                    continue
                if not p.fs.exists(child) or p.fs.device(child) != root_dev:
                    continue
                ended = history.ended_at(child)
                if ended is None or self._now - ended < gate_s:
                    continue
                if self._pr_tied(child, history, open_prs):
                    why = "tied to an open PR" if open_prs is not None else "tied to a PR and open PRs are unknown"
                    self._skipped.append(Skipped(path=child, size_bytes=0, reason=f"root floor step-down: {why}"))
                    continue
                for pick in self._allowed(child, history, reserved):
                    if already(pick) or any(c.path == pick for c in chosen) or pick in self._kept:
                        continue
                    try:
                        pool.append((p.fs.stats(pick).newest_ts, pick))
                    except IncompleteTreeError as exc:
                        self._keep_unread(pick, exc)
            for _, pick in sorted(pool):
                if gained >= shortfall:
                    break
                reason = (
                    f"root floor step-down: ledger jobs ended {days:g}+ days ago, untouched {days:g} days, "
                    f"no open PR; {shortfall / 1024**3:.2f} GiB short on {s.root_mount.as_posix()}"
                )
                cand = self._gate(pick, Category.CI_JOB, gate_s, reason, max(gate_s, s.idle_hours * 3600.0))
                if cand is not None:
                    cand = self._with_custody(pick, cand)
                if cand is not None:
                    chosen.append(cand)
                    gained += cand.size_bytes
                    used_step = days
            if gained >= shortfall:
                break
        return chosen, used_step

    def _with_custody(self, path: str, cand: Candidate) -> Candidate | None:
        """Keep an allow-listed path that holds Git work kept nowhere else; unobservable custody keeps it too."""
        p = self._p
        try:
            unpreserved = p.custody.unpreserved_work(path)
        except SourceCustodyUnknownError as exc:
            self._keep(path, cand, f"source custody unknown: {exc}")
            return None
        if unpreserved is not None:
            self._keep(path, cand, unpreserved)
            return None
        # The checks read the tree and may refresh atimes; a write during them keeps the dir, and apply then compares
        # against what was seen after them instead of the idle window.
        try:
            after = p.fs.stats(path)
        except IncompleteTreeError as exc:
            self._keep_unread(path, exc)
            return None
        if after.newest_mtime > self._now - cand.age_seconds + 1.0:
            self._keep(path, cand, "written during the source custody check")
            return None
        return cand.model_copy(update={"activity_baseline_ts": after.newest_ts})

    def _allowed(self, child: str, history: JobDirHistory, reserved: set[str]) -> list[str]:
        """The allow-listed paths in `child`, judged once. Whatever they do not cover is reported to its owner."""
        if child in self._picks:
            return self._picks[child]
        root = posixpath.dirname(child)
        named = sorted(history.paths_of.get(child, ()))
        why: dict[str, str] = {}
        try:
            for path in named:
                fault = self._fault(path, root, reserved)
                if fault is not None:
                    why[path] = fault
        except SourceCustodyUnknownError as exc:
            self._picks[child] = []
            kept = Skipped(path=child, size_bytes=0, reason=f"source custody unknown: {exc}")
            self._kept[child] = kept
            self._skipped.append(kept)
            return []
        for path in named:
            if path not in why and any(_below(bad, path) for bad in list(why)):
                why[path] = "holds a named path below it that does not qualify"
        ok = [path for path in named if path not in why]
        picks = [path for path in ok if not any(_below(path, other) for other in ok)]
        self._picks[child] = picks
        if child not in picks:
            self._notice(child, history, why)
        return picks

    def _fault(self, path: str, root: str, reserved: set[str]) -> str | None:
        """Why a ledger-named path is not a candidate, or None when it is one. Raises when custody is unobservable."""
        p, s = self._p, self._s
        if path in reserved:
            return "a configured root"
        if PurePosixPath(path).name in s.ci_job_keep_names:
            return "kept by name"
        if not p.fs.exists(path):
            return "no longer exists"
        if p.fs.resolve(path) != posixpath.join(p.fs.resolve(root), posixpath.relpath(path, root)):
            return "reached through a link"
        if not p.provenance.inspect(path).reproducible:
            return "no Git work tree or lock file of its own (not a directory, or not provably reproducible)"
        return None

    def _notice(self, child: str, history: JobDirHistory, why: dict[str, str]) -> None:
        """`child` is not taken whole: keep it and tell its owner which named paths did not qualify."""
        if any(n.path == child for n in self._notices):
            return
        try:
            size = self._p.fs.stats(child).size_bytes
        except IncompleteTreeError:
            size = 0  # unknown: the dir is kept and its owner is told either way
        faults = "; ".join(f"{posixpath.relpath(k, child)}: {v}" for k, v in sorted(why.items())[:5])
        more = len(why) - 5
        reason = (
            "only dirs a ledger row names exactly and that hold their own Git work tree or lock file are removed; "
            "not provably reproducible, kept"
            + (f" ({faults}{f'; +{more} more' if more > 0 else ''})" if faults else " (no row names this dir itself)")
        )
        if child not in self._kept:
            self._kept[child] = Skipped(path=child, size_bytes=size, reason=reason)
            self._skipped.append(self._kept[child])
        self._notices.append(
            OwnerNotice(
                path=child,
                size_bytes=size,
                owner=history.owner_of(child),
                jobs=sorted(history.ids_of.get(child, ()))[:5],
                reason=reason,
            )
        )

    def _keep_unread(self, path: str, exc: IncompleteTreeError) -> None:
        self._kept[path] = unobserved_skip(path, exc)
        self._skipped.append(self._kept[path])

    def _keep(self, child: str, cand: Candidate, reason: str) -> None:
        kept = Skipped(path=child, size_bytes=cand.size_bytes, reason=reason)
        self._kept[child] = kept
        self._skipped.append(kept)

    @staticmethod
    def _pr_tied(child: str, history: JobDirHistory, open_prs: OpenPrs | None) -> bool:
        texts = history.texts_of.get(child, [])
        repos = {repo for _, repo in texts}
        # The dir name inherits the repository only when every row that names the dir agrees on it.
        own_repo = next(iter(repos)) if len(repos) == 1 else None
        known = open_prs.repos if open_prs is not None else frozenset()
        refs = pr_refs(PurePosixPath(child).name, known, own_repo)
        for text, repo in texts:
            refs |= pr_refs(text, known, repo)
        if not refs:
            return False
        if open_prs is None:
            return True  # unknown: keep every PR-tied dir
        # `pr12` in a job text beside a dir named `<repo>-pr12` is the same PR, not one of an unknown repository.
        attributed = {ref.number for ref in refs if ref.repo is not None}
        return any(open_prs.is_open(ref) for ref in refs if ref.repo is not None or ref.number not in attributed)
