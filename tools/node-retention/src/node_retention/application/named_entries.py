"""Plan the removal of exactly the entries an owner named, in place of a raw delete.

As decided in docs/adr/node_disk_retention_adr.md, "Named entries (0.17.0)". The applier does the rest: manifest first,
then the same last-moment checks as every other removal.
"""

from __future__ import annotations

import posixpath

from node_retention.application.planning import Ports
from node_retention.application.safety import running_jobs, unsafe_reason
from node_retention.config import Settings
from node_retention.domain.errors import NamedEntriesRefusedError, RetentionError, SourceCustodyUnknownError
from node_retention.domain.models import Candidate, Category, Outcome, Plan, Skipped
from node_retention.domain.rules import in_use, is_within, matches_any


def _duplicates(names: list[str]) -> list[str]:
    return sorted({n for n in names if names.count(n) > 1})


def _protected(settings: Settings, root: str, name: str, path: str) -> str | None:
    """Why the policy itself keeps `path`, whoever names it; None when it does not."""
    roots = [r.as_posix() for r in settings.deletion_roots()]
    if not any(is_within(root, r) for r in roots if r != settings.home.as_posix()):
        return f"{root} is not at or below a retention root other than the home directory"
    if matches_any(path, settings.protected_globs):
        return f"{path} is a protected path"
    kept = [*roots, settings.state_dir.as_posix(), settings.ledger_path.as_posix()]
    if held := next((k for k in kept if is_within(k, path)), None):
        return f"{path} holds {held}, which the node's own tools use"
    if name in settings.ci_job_keep_names and root in [r.as_posix() for r in (settings.ci_root, *settings.ci_job_roots)]:
        return f"{path} is tooling, not a job directory"
    return None


def _custody(ports: Ports, path: str) -> str | None:
    try:
        return ports.custody.unpreserved_work(path)
    except SourceCustodyUnknownError as exc:
        return f"source custody unknown: {exc}"


class _Uses:
    """What is in use on the node now, read once for the whole list."""

    def __init__(self, settings: Settings, ports: Ports) -> None:
        self._s, self._p = settings, ports
        self._jobs = running_jobs(settings, ports.jobs, ports.procs)
        self._mount_points = ports.fs.mount_points()
        self._open = ports.procs.open_paths()
        self._mounted = ports.docker.mount_sources()

    def unsafe(self, path: str) -> tuple[Outcome, str] | None:
        return unsafe_reason(self._s, self._p.fs, path, self._jobs, self._mount_points)

    def by(self, path: str, *, has_socket: bool) -> str | None:
        if has_socket:
            return "holds a Unix socket"
        if in_use(path, self._open):
            return "open by a process"
        return "mounted in a container" if in_use(path, self._mounted) else None


def plan_named_entries(
    settings: Settings, ports: Ports, root: str, names: list[str], *, reason: str, accepted: dict[str, str]
) -> Plan:
    """One candidate per name directly under `root`; any doubt about the list refuses the whole of it."""
    problems: list[str] = []
    if not names:
        problems.append("no entry was named")
    if not reason.strip():
        problems.append("a reason is required")
    problems += [f"{n!r} is named twice" for n in _duplicates(names)]
    problems += [f"{n!r} is accepted as unpreserved but not named" for n in sorted(set(accepted) - set(names))]
    problems += [f"{n!r} is accepted as unpreserved without a reason" for n, why in accepted.items() if not why.strip()]
    now = ports.clock.now()
    try:
        uses = _Uses(settings, ports)
    except (RetentionError, OSError) as exc:
        raise NamedEntriesRefusedError([*problems, f"what is in use cannot be read: {exc}"]) from exc
    candidates: list[Candidate] = []
    skipped: list[Skipped] = []
    for name in names:
        path = posixpath.join(root, name)
        if name != name.strip() or name in ("", ".", "..") or "/" in name or any(c in name for c in "*?[]"):
            problems.append(f"{name!r} is not one exact entry name")
            continue
        if not ports.fs.exists(path):
            problems.append(f"{path} does not exist")
            continue
        unsafe = uses.unsafe(path)
        if unsafe and unsafe[0] is Outcome.SKIPPED_UNSAFE:
            problems.append(f"{path}: {unsafe[1]}")
            continue
        if why := _protected(settings, root, name, path):
            problems.append(why)
            continue
        try:
            before = ports.fs.stats(path)
            kept = _custody(ports, path)
            after = ports.fs.stats(path)
        except (RetentionError, OSError) as exc:
            problems.append(f"{path} cannot be read completely: {exc}")
            continue
        if after.newest_mtime > before.newest_mtime:
            problems.append(f"{path} was written during the source custody check")
        if kept and name not in accepted:
            problems.append(f"{path} holds work that is not preserved elsewhere: {kept}")
        busy = unsafe[1] if unsafe else uses.by(path, has_socket=after.has_socket)
        if busy:
            skipped.append(Skipped(path=path, size_bytes=after.size_bytes, reason=busy))
            continue
        note = f"; unpreserved work accepted ({kept}): {accepted[name]}" if kept and name in accepted else ""
        candidates.append(
            Candidate(
                category=Category.NAMED,
                action="remove_path",
                path=path,
                size_bytes=after.size_bytes,
                age_seconds=max(0.0, now - after.newest_mtime),
                reason=reason.strip() + note,
                # What was seen after the custody check, which itself reads the tree: any later use keeps the entry.
                activity_baseline_ts=after.newest_ts,
                accepted_unpreserved=kept,
            )
        )
    if problems:
        raise NamedEntriesRefusedError(problems)
    free = ports.fs.free_bytes(settings.root_mount.as_posix())
    device = ports.fs.device(settings.root_mount.as_posix())
    return Plan(
        host=settings.host,
        generated_at=now,
        root_free_bytes=free,
        root_floor_bytes=settings.floor_bytes,
        budget_bytes=settings.budget_bytes,
        budget_used_bytes=0,
        floor_violated=free < settings.floor_bytes,
        root_reclaimable_bytes=sum(c.size_bytes for c in candidates if ports.fs.device(c.path) == device),
        candidates=candidates,
        skipped=skipped,
    )
