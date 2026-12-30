"""Retention of the RAM-backed job trees under `/dev/shm/agent-jobs`.

Decision record: docs/adr/node_disk_retention_adr.md, section "Tmpfs job trees". Read-only: it proposes candidates,
and the planner's gate decides whether a path is in use (open file, cwd, container mount, running job of the ledger).

Rules, evaluated per tree and then for the whole directory:

1. a tree named `<UTC stamp>-<pid>` goes one hour after its pid died; while the pid lives it stays;
2. any other tree untouched for `shm_idle_hours` (24 h) goes whatever its lane does;
3. a tree whose `.agent-job` record names a creator pid that is gone goes one hour after its last use;
3b. any other tree untouched for `shm_idle_minutes` (120 min) goes when its lane has no job running (a job waiting
    for admission holds no tree, and the placeholder lane `unspecified` owns nothing);
3c. a tree not written for `shm_idle_hours` goes `shm_read_protect_hours` after its last read (a daily scan of the
    node refreshes every atime; the same limit applies to strays);
3d. reads extend a tree's life once, by at most its own window and `shm_read_protect_hours`, counted from the last
    write; and a tree whose every ledger job is over takes the window of 3b under any name
    (section "Finished jobs, bounded reads and evidence (0.22.0)");
(A jobs root on a disk follows `disk_job_trees.py` instead.)
4. while the directory exceeds `shm_cap_gib`, the oldest trees idle for at least `shm_cap_min_idle_minutes` go first.

Under every rule a tree that holds Git work kept nowhere else (uncommitted or untracked changes, commits, tags or
stashes on no remote-tracking branch), or whose custody cannot be observed, is kept (section "Tmpfs collection apart
from the root hold"). A tree kept for the work it holds still gives up its regenerable subtrees (`.venv`,
`node_modules`, test scratch), each behind the same gates and its own custody check; a tree whose custody is unknown
gives up nothing (section "Regenerable subtrees and finished-lane directories").

Directories directly under `/dev/shm` follow the stray rule: 48 h idle, or `shm_idle_minutes` when their name starts
with a finished lane of the ledger, or `shm_dead_idle_hours` when a pid in the name is gone.
"""

from __future__ import annotations

from collections.abc import Callable
from fnmatch import fnmatch
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from node_retention.application.cache_marker import read_cache_marker
from node_retention.application.disk_job_trees import disk_candidates, in_memory, type_unknown
from node_retention.application.releases import why_kept
from node_retention.application.unobserved import unobserved_skip
from node_retention.config import Settings
from node_retention.domain.errors import IncompleteTreeError, SourceCustodyUnknownError
from node_retention.domain.job_trees import named_trees
from node_retention.domain.models import Candidate, Category, Skipped, TreeStats
from node_retention.domain.rules import (
    in_use,
    job_lanes,
    job_pid,
    lane_of,
    overlaps,
    parse_job_record,
    stray_name_pid,
)

if TYPE_CHECKING:
    from node_retention.application.planning_types import Ports

HOUR = 3600.0
MINUTE = 60.0

# gate(path, category, min_age_s, reason, idle_s, read_limit_s=...) -> Candidate | None; records its own skip reason.
Gate = Callable[..., Candidate | None]

# `relatime` records at most one read a day.
_RELATIME_READ_WINDOW = 25 * HOUR


class ShmTreePolicy:
    def __init__(
        self,
        settings: Settings,
        ports: Ports,
        gate: Gate,
        skipped: list[Skipped],
        now: float,
        held: set[str],
    ) -> None:
        """`held`: paths open in a process or bind-mounted into a container, read once by the planner."""
        self._s = settings
        self._p = ports
        self._held = held
        self._policy_gate = gate
        self._skipped = skipped
        self._now = now
        self.unknown_roots: list[str] = []
        self._kept_for_lane: set[str] = set()
        self._reclaimed: dict[str, Candidate] = {}  # regenerable subtrees of custody-kept trees, by path

    def candidates(self) -> list[Candidate]:
        s, p = self._s, self._p
        # Fails closed: an unreadable ledger raises, so no tree is judged without knowing the active lanes.
        rows = self._rows = p.jobs.rows()
        self.unknown_roots = [
            r.as_posix() for r in (s.shm_jobs_root, s.shm_stray_root) if r is not None and type_unknown(p, r.as_posix())
        ]
        for root in self.unknown_roots:
            reason = "filesystem type unknown: the mount table does not say if this is memory or a disk"
            self._skipped.append(Skipped(path=root, size_bytes=0, reason=reason))
        if s.shm_jobs_root.as_posix() in self.unknown_roots:
            return self._memory_strays(rows)
        if not in_memory(p, s.shm_jobs_root.as_posix()):
            return self._on_disk(rows) + self._memory_strays(rows)
        known, active = job_lanes(rows, p.procs.is_alive)
        self._roots = tuple(r.as_posix() for r in (s.shm_jobs_root, s.shm_stray_root) if r is not None)
        self._active = active
        self._named = named_trees(rows, self._roots)
        trees: list[tuple[str, TreeStats]] = []
        jobs_root = p.fs.resolve(s.shm_jobs_root.as_posix())
        for path in p.fs.children(s.shm_jobs_root.as_posix()):
            # A link holds no tmpfs bytes; judging it would read its target, a relocated tree on a slow disk.
            if p.fs.resolve(path) != f"{jobs_root}/{PurePosixPath(path).name}":
                self._skipped.append(Skipped(path=path, size_bytes=0, reason="a link; its target is not read"))
                continue
            if p.fs.exists(path):
                try:
                    trees.append((path, p.fs.stats(path)))
                except IncompleteTreeError as exc:
                    self._keep_unobserved(path, exc)
        total = sum(st.size_bytes for _, st in trees)
        chosen: list[Candidate] = []
        kept_for_lane = self._kept_for_lane
        waiting: list[tuple[str, TreeStats]] = []  # not collectable by rules 1-3, still eligible for rule 4
        for path, st in trees:
            try:
                cand, evictable = self._judge(path, st, known, active)
            except IncompleteTreeError as exc:
                self._keep_unobserved(path, exc)
                continue
            if cand is not None:
                chosen.append(cand)
            elif evictable:
                waiting.append((path, st))
        remaining = total - sum(c.size_bytes for c in chosen)
        if remaining > s.shm_cap_bytes:
            reason = f"{s.shm_jobs_root.as_posix()} holds {total / 1024**3:.1f} GiB, cap {s.shm_cap_gib:g} GiB: oldest idle first"
            for path, _ in sorted(waiting, key=lambda item: (item[0] in kept_for_lane, item[1].newest_ts)):
                if remaining <= s.shm_cap_bytes:
                    break
                # The cap may reach a tree whose lane still runs: such a tree gives up nothing but its whole self.
                try:
                    cand = self._gate(path, Category.SHM, 0.0, reason, s.shm_cap_min_idle_minutes * MINUTE, reclaim=False, bound_reads=False)
                except IncompleteTreeError as exc:
                    self._keep_unobserved(path, exc)
                    continue
                if cand is not None:
                    chosen.append(cand)
                    remaining -= cand.size_bytes
        chosen += self._memory_strays(rows)
        # Checked after every rule has run: a subtree is proposed once, and never beside its own whole tree.
        whole = [c.path for c in chosen]
        return chosen + [c for path, c in self._reclaimed.items() if not any(overlaps(path, w) for w in whole)]

    def _on_disk(self, rows: list[dict[str, object]]) -> list[Candidate]:
        """The jobs root is not memory: neither the cap nor the hourly windows apply to it."""
        s, p = self._s, self._p
        self._roots = (s.shm_jobs_root.as_posix(),)
        self._active = job_lanes(rows, p.procs.is_alive)[1]
        self._named = named_trees(rows, self._roots)

        def gate(path: str, reason: str, idle_s: float) -> Candidate | None:
            try:
                return self._gate(path, Category.SHM, 0.0, reason, idle_s, reclaim=False, bound_reads=False)
            except IncompleteTreeError as exc:
                self._keep_unobserved(path, exc)
                return None

        def released_cache(path: str) -> Candidate | None:
            try:
                cand = self._judge(path, p.fs.stats(path), set(), self._active)[0]
                # The marker is read again there. Without its release only the hourly rules would be left, and those
                # are for memory.
                return cand if cand is not None and cand.cache_marker is not None and cand.cache_marker.release_requested else None
            except IncompleteTreeError as exc:
                self._keep_unobserved(path, exc)
                return None

        return disk_candidates(s, p, rows, gate, released_cache, self._skipped)

    def _memory_strays(self, rows: list[dict[str, object]]) -> list[Candidate]:
        root = self._s.shm_stray_root
        if root is None or not in_memory(self._p, root.as_posix()):
            return []
        known, active = job_lanes(rows, self._p.procs.is_alive)
        self._roots = tuple(r.as_posix() for r in (self._s.shm_jobs_root, root))
        self._active, self._named = active, named_trees(rows, self._roots)
        return self._strays(known, active)

    def _strays(self, known: set[str], active: set[str]) -> list[Candidate]:
        """This user's tmpfs entries outside the job trees: untouched, unused, unnamed by a running job.

        The idle window shortens when the name shows the job is over: a lane of the ledger with no job running (the
        job-tree window) or a dead pid in the name (the dead-pid window). Any other directory keeps the stray window.
        """
        s, p = self._s, self._p
        if s.shm_stray_root is None:
            return []
        chosen: list[Candidate] = []
        # Another rule's root (or a directory holding one) is judged by that rule, never as a stray.
        roots = [
            r.as_posix()
            for r in (s.shm_jobs_root, *s.pytest_scratch_roots, *s.cache_roots, *s.cache_units, *s.ci_scratch_roots)
        ]
        for path in p.fs.children(s.shm_stray_root.as_posix()):
            name = PurePosixPath(path).name
            if any(fnmatch(name, pattern) for pattern in s.shm_stray_keep_names):
                continue
            # A symlink or another user's entry is not this tool's to remove.
            if p.fs.resolve(path) != path or any(overlaps(path, r) for r in roots):
                continue
            if self._release(path, name, chosen):
                continue
            reason, idle_s = self._stray_window(name, known, active)
            window = idle_s
            quiet = lane_of(name, known) not in active and not self._named_by_busy_lane(path)
            try:
                # Files may be the only copy of an archive, and a tree with another user's files is not ours.
                if not p.fs.is_dir(path):
                    continue
                if not p.fs.owned_by_user_or_root(path):
                    reason = "stray belongs to another user or holds another user's files"
                    self._skipped.append(Skipped(path=path, size_bytes=0, reason=reason))
                    continue
                cache = read_cache_marker(p.fs, path)
                if cache is not None:
                    if name.startswith(".alc-tomb-") or cache.owner in active:
                        self._skipped.append(Skipped(
                            path=path, size_bytes=p.fs.stats(path).size_bytes,
                            reason="cache quarantine or running owner protects stray",
                        ))
                        continue
                    if not cache.release_requested:
                        idle_s = max(idle_s, self._ceiling(path))
                else:
                    unwritten = self._now - p.fs.stats(path).newest_mtime
                    if idle_s > self._read_window(path) and unwritten >= idle_s:
                        reason = f"stray tmpfs directory not written for {unwritten / HOUR:.0f} h; reads protect it less"
                        idle_s = self._read_window(path)
                cand = self._gate(path, Category.SHM, 0.0, reason, idle_s, reclaim=cache is None, bound_reads=cache is None and quiet, window_s=window)
                if cand is not None and cache is not None:
                    cand = cand.model_copy(update={"cache_marker": cache, "save_evidence": False})
            except IncompleteTreeError as exc:
                self._keep_unobserved(path, exc)
                continue
            if cand is not None:
                chosen.append(cand)
        return chosen

    def _release(self, path: str, name: str, chosen: list[Candidate]) -> bool:
        """Judge a tree that a person released. The checks of the release replace source custody and the evidence copy, so
        any change since then keeps the tree; reads do not, because the checks read it all."""
        release = self._s.shm_release
        checked = release.verified_ts(name, self._now) if release is not None else None
        if release is None or checked is None:
            return False
        try:
            if not self._p.fs.is_dir(path) or not self._p.fs.owned_by_user_or_root(path):
                return False
            before = self._p.fs.stats(path)
            commit = release.trees[name]
            kept = why_kept(path, before, checked, commit, self._rows, self._p.fs, self._p.procs)
            if kept is not None:
                self._skipped.append(Skipped(path=path, size_bytes=before.size_bytes, reason=f"released, but {kept}"))
                return True
            reason = f"finished run released by {release.released_by}; commit and receipts stored elsewhere"
            cand = self._policy_gate(path, Category.SHM, 0.0, reason, 0.0)
        except IncompleteTreeError as exc:
            self._keep_unobserved(path, exc)
            return True
        if cand is not None:
            chosen.append(cand.model_copy(update={
                "released_ts": checked, "released_commit": commit, "activity_baseline_ts": before.newest_ts,
            }))
        return True

    def _read_window(self, path: str) -> float:
        """Seconds a read protects a tree whose last write is old; longer where a repeated read is not recorded."""
        window = self._s.shm_read_protect_hours * HOUR
        return window if self._p.fs.records_every_read(path) else max(window, _RELATIME_READ_WINDOW)

    def _ceiling(self, path: str) -> float:
        """Idle seconds after which a tree goes whatever its lane does."""
        ceiling = self._s.shm_idle_hours * HOUR
        return ceiling if self._p.fs.records_every_read(path) else max(ceiling, _RELATIME_READ_WINDOW)

    def _job_over(self, path: str) -> bool:
        """True when ledger jobs named the tree, all are over, the last one ended a job-tree window ago, and none of
        their lanes has another job running: that job may use the tree without naming it."""
        tree = self._named.get(path)
        if tree is None or tree.ended_at is None or self._named_by_busy_lane(path):
            return False
        return self._now - tree.ended_at >= self._s.shm_idle_minutes * MINUTE

    def _named_by_busy_lane(self, path: str) -> bool:
        tree = self._named.get(path)
        return tree is not None and bool(tree.lanes & self._active)

    def _read_limit(self, path: str, idle_s: float) -> float:
        """Seconds without a write after which a read no longer protects a tree: its window plus one bounded extension.

        A sweep of the node reads every file again and again, so a window that each read restarts may never end."""
        return idle_s + min(idle_s, self._read_window(path))

    def _keep_unobserved(self, path: str, exc: IncompleteTreeError) -> None:
        self._skipped.append(unobserved_skip(path, exc))

    def _stray_window(self, name: str, known: set[str], active: set[str]) -> tuple[str, float]:
        """(reason, idle seconds) for a stray directory: the finished-lane and dead-pid windows, else the stray one."""
        s, p = self._s, self._p
        lane = lane_of(name, known)
        if lane not in active and s.shm_stray_root and self._job_over(f"{s.shm_stray_root.as_posix()}/{name}"):
            reason = f"stray tmpfs directory untouched for {s.shm_idle_minutes:g} min; every ledger job in it is over"
            return reason, s.shm_idle_minutes * MINUTE
        if lane is not None and lane not in active:
            reason = f"stray tmpfs directory untouched for {s.shm_idle_minutes:g} min; lane {lane} has no job running"
            return reason, s.shm_idle_minutes * MINUTE
        pid = stray_name_pid(name)
        busy = self._named_by_busy_lane(f"{s.shm_stray_root}/{name}")
        if pid is not None and lane is None and not busy and not p.procs.is_alive(pid):
            reason = f"stray tmpfs directory untouched for {s.shm_dead_idle_hours:g} h; pid {pid} in its name is gone"
            return reason, s.shm_dead_idle_hours * HOUR
        reason = f"stray tmpfs directory untouched for {s.shm_stray_hours:g} h and used by no running job"
        return reason, s.shm_stray_hours * HOUR

    def _judge(self, path: str, st: TreeStats, known: set[str], active: set[str]) -> tuple[Candidate | None, bool]:
        """(candidate, evictable by the cap). A tree in use or owned by a live pid is never evictable."""
        s = self._s
        name = PurePosixPath(path).name
        idle = max(0.0, self._now - st.newest_ts)
        ceiling = self._ceiling(path)
        if any(fnmatch(name, pattern) for pattern in s.shm_job_keep_names):
            self._skipped.append(Skipped(path=path, size_bytes=st.size_bytes, reason="kept by name in the settings"))
            return None, False
        pid = job_pid(name)
        if pid is not None and self._p.procs.is_alive(pid):
            self._skipped.append(Skipped(path=path, size_bytes=st.size_bytes, reason=f"job pid {pid} is alive"))
            return None, False
        cache = read_cache_marker(self._p.fs, path)
        if cache is not None:
            if name.startswith(".alc-tomb-"):
                self._skipped.append(Skipped(path=path, size_bytes=st.size_bytes, reason="ALC quarantine owns cache expiry"))
                return None, False
            if cache.owner in active:
                self._skipped.append(Skipped(path=path, size_bytes=st.size_bytes, reason="cache owner has a running job"))
                return None, False
            if not cache.release_requested and idle < ceiling:
                self._skipped.append(Skipped(path=path, size_bytes=st.size_bytes, reason="cache is recent and release was not requested"))
                return None, False
            window = 0.0 if cache.release_requested else ceiling
            reason = "cache owner requested release" if cache.release_requested else "cache exceeded its idle age"
            candidate = self._gate(path, Category.SHM, 0.0, reason, window, reclaim=False, bound_reads=False)
            return (None if candidate is None else candidate.model_copy(update={"cache_marker": cache, "save_evidence": False})), False
        if pid is not None:
            quiet = not self._named_by_busy_lane(path)
            reason = f"job pid {pid} is dead"
            return self._gate(path, Category.SHM, 0.0, reason, s.shm_dead_idle_hours * HOUR, bound_reads=quiet), False
        # A gate `.agent-job` record (lanes_job_dir, or run.sh stamping a hand-made checkout) names its creator: once
        # that process is gone the tree is a dead job's tree, whatever its lane does.
        record_who, owner = None, None
        record = self._p.fs.read_record(f"{path}/.agent-job")
        if record is not None:
            record_who, owner = parse_job_record(record)
        # While a lane of the tree has a job running, that job may read it: every read counts.
        quiet = not ({record_who, lane_of(name, known)} & active) and not self._named_by_busy_lane(path)
        if record is not None:
            if owner is not None and not self._p.procs.is_alive(owner):
                reason = f"creator pid {owner} of its .agent-job record is gone"
                return self._gate(path, Category.SHM, 0.0, reason, s.shm_dead_idle_hours * HOUR, bound_reads=quiet), False
        unwritten = max(0.0, self._now - st.newest_mtime)
        if quiet and unwritten >= self._read_limit(path, ceiling):
            idle = unwritten
        if idle >= ceiling:
            reason = f"tree untouched for {idle / HOUR:.1f} h (limit {ceiling / HOUR:g} h, any lane)"
            return self._gate(path, Category.SHM, 0.0, reason, ceiling, bound_reads=quiet), False
        if unwritten >= s.shm_idle_hours * HOUR and idle >= self._read_window(path):
            reason = f"tree not written for {unwritten / HOUR:.1f} h and not read for {idle / HOUR:.1f} h (any lane)"
            return self._gate(path, Category.SHM, 0.0, reason, self._read_window(path), bound_reads=quiet, window_s=ceiling), False
        lane = lane_of(name, known) or (record_who if record_who in known else None)
        over = self._job_over(path)
        if lane in active or (lane is None and not over):
            # An unknown lane left no ledger row, so nothing says its job is over: it is kept like an active lane.
            self._kept_for_lane.add(path)
            self._skipped.append(
                Skipped(
                    path=path,
                    size_bytes=st.size_bytes,
                    reason=f"lane {lane} has a job running"
                    if lane
                    else f"no ledger lane owns it; kept until the {ceiling / HOUR:g} h ceiling",
                )
            )
            return None, self._usable(path)
        window = s.shm_idle_minutes * MINUTE
        if unwritten >= self._read_limit(path, window):
            idle = unwritten
        if idle >= window:
            why = "every ledger job in it is over" if over else f"lane {lane} has no job running"
            reason = f"tree untouched for {idle / MINUTE:.0f} min (limit {s.shm_idle_minutes:g} min); {why}"
            return self._gate(path, Category.SHM, 0.0, reason, s.shm_idle_minutes * MINUTE), False
        self._skipped.append(
            Skipped(
                path=path,
                size_bytes=st.size_bytes,
                reason=f"used {idle / MINUTE:.0f} min ago, gate {s.shm_idle_minutes:g} min",
            )
        )
        return None, self._usable(path)

    def _gate(
        self,
        path: str,
        category: Category,
        min_age_s: float,
        reason: str,
        idle_s: float | None,
        *,
        reclaim: bool = True,
        bound_reads: bool = True,
        window_s: float | None = None,
    ) -> Candidate | None:
        """The planner's gate, then source custody: a tree holding Git work kept nowhere else, or whose custody
        cannot be observed, is never a candidate under any rule, the cap included.

        A tree kept because it holds such work (not one whose custody is unknown) still gives up its regenerable
        subtrees (`reclaim`): see `_reclaim_regenerable`."""
        # A read protects for less than the window here once the tree is old; the limit still counts from the full one.
        window = window_s or idle_s
        limit = self._read_limit(path, window) if bound_reads and window else None
        cand = self._policy_gate(path, category, min_age_s, reason, idle_s, read_limit_s=limit)
        if cand is None:
            return None
        known_work = False
        try:
            unpreserved = self._p.custody.unpreserved_work(path)
            known_work = unpreserved is not None
        except SourceCustodyUnknownError as exc:
            unpreserved = f"source custody unknown: {exc}"
        if unpreserved is not None:
            self._skipped.append(Skipped(path=path, size_bytes=cand.size_bytes, reason=unpreserved))
            if known_work and reclaim:
                self._reclaim_regenerable(path, unpreserved, idle_s)
            return None
        # The custody check reads `.git` and may refresh atimes; a write during it keeps the tree, and apply then
        # compares against what was seen after the check instead of the idle window.
        after = self._p.fs.stats(path)
        if after.newest_mtime > self._now - cand.age_seconds + 1.0:
            reason = "written during the source custody check"
            self._skipped.append(Skipped(path=path, size_bytes=cand.size_bytes, reason=reason))
            return None
        whole = PurePosixPath(path).parent.as_posix() in self._roots
        return cand.model_copy(update={"activity_baseline_ts": after.newest_ts, "save_evidence": whole})

    def _reclaim_regenerable(self, tree: str, kept_for: str, idle_s: float | None) -> None:
        """Propose the regenerable subtrees (`.venv`, `node_modules`, test scratch) of a tree that source custody keeps.

        The tree passed its idle, open-file and mount gates; each subtree then passes them again on its own, and its
        own custody check, so a repository nested inside it is kept. The bare repositories, refs, bundles and evidence
        files beside it stay. Large trees only: a handful of megabytes is not worth a removal."""
        s, p = self._s, self._p
        if not s.shm_regenerable_names:
            return
        reason = f"regenerable subtree of a tree kept for source custody ({kept_for})"
        for sub in p.fs.find_dirs(tree, s.shm_regenerable_names, s.shm_regenerable_depth):
            if sub in self._reclaimed:
                continue
            try:
                if p.fs.stats(sub).size_bytes < s.shm_regenerable_min_mib * 1024**2:
                    continue
            except IncompleteTreeError as exc:
                # A subtree that changes while it is read is in use; it must not stop the rest of the run.
                self._skipped.append(Skipped(path=sub, size_bytes=0, reason=f"unreadable while judged: {exc}"))
                continue
            cand = self._gate(sub, Category.SHM, 0.0, reason, idle_s, reclaim=False)
            if cand is not None:
                self._reclaimed[sub] = cand

    def _usable(self, path: str) -> bool:
        """True unless a process or container uses the tree (the cap never evicts those)."""
        return not in_use(path, self._held)
