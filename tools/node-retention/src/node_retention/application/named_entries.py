"""Plan the removal of exactly the entries an owner named, in place of a raw delete.

As decided in docs/adr/node_disk_retention_adr.md, "Named entries (0.17.0)". The applier does the rest: manifest first,
then the same last-moment checks as every other removal.
"""

from __future__ import annotations

import posixpath

from node_retention.application.planning import Ports
from node_retention.config import Settings
from node_retention.domain.errors import NamedEntriesRefusedError, SourceCustodyUnknownError
from node_retention.domain.models import Candidate, Category, Plan


def _duplicates(names: list[str]) -> list[str]:
    return sorted({n for n in names if names.count(n) > 1})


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
    candidates: list[Candidate] = []
    for name in names:
        path = posixpath.join(root, name)
        if name != name.strip() or name in ("", ".", "..") or "/" in name or any(c in name for c in "*?[]"):
            problems.append(f"{name!r} is not one exact entry name")
        elif not ports.fs.exists(path):
            problems.append(f"{path} does not exist")
        elif not settings.is_allowed_target(path):
            problems.append(f"{path} is outside the configured retention roots")
        else:
            stats = ports.fs.stats(path)
            try:
                kept = ports.custody.unpreserved_work(path)
            except SourceCustodyUnknownError as exc:
                kept = f"source custody unknown: {exc}"
            if kept and name not in accepted:
                problems.append(f"{path} holds work that is not preserved elsewhere: {kept}")
            note = f"; unpreserved work accepted ({kept}): {accepted[name]}" if kept and name in accepted else ""
            candidates.append(
                Candidate(
                    category=Category.NAMED,
                    action="remove_path",
                    path=path,
                    size_bytes=stats.size_bytes,
                    age_seconds=max(0.0, now - stats.newest_mtime),
                    reason=reason.strip() + note,
                    # Checked against the state seen here, so a write or read after this plan keeps the entry.
                    activity_baseline_ts=max(stats.newest_ts, ports.clock.now()),
                )
            )
    if problems:
        raise NamedEntriesRefusedError(problems)
    free = ports.fs.free_bytes(settings.root_mount.as_posix())
    return Plan(
        host=settings.host,
        generated_at=now,
        root_free_bytes=free,
        root_floor_bytes=settings.floor_bytes,
        budget_bytes=settings.budget_bytes,
        budget_used_bytes=0,
        floor_violated=free < settings.floor_bytes,
        candidates=candidates,
        skipped=[],
    )
