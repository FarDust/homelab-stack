"""Which directories the finished jobs of the ledger named; docs/adr/node_disk_retention_adr.md, "Finished jobs"."""

from __future__ import annotations

import posixpath
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime

from node_retention.domain.rules import FINISHED_EVENTS, is_within

_PATH_FIELDS = ("where_fs", "where", "workdir", "tmpdir")


@dataclass
class FinishedTrees:
    """Per tree: when a job that named it last wrote a row. A tree with any job that may still run is absent."""

    last_row_ts: dict[str, float] = field(default_factory=dict)

    def ended_at(self, tree: str) -> float | None:
        return self.last_row_ts.get(tree)


def finished_trees(
    rows: list[dict[str, object]], roots: tuple[str, ...], is_alive: Callable[[int], bool]
) -> FinishedTrees:
    """Direct children of `roots` that ledger jobs named, when every one of those jobs is over.

    A job is over when its last row (notes aside) is `end` or `refused`, or its pid is gone. A row without a readable
    time proves nothing about how long the job has been over, so its trees are left to the other rules.
    """
    last: dict[str, dict[str, object]] = {}
    named: dict[str, set[str]] = {}
    for row in rows:
        job_id = row.get("id")
        if not isinstance(job_id, str) or not job_id or row.get("event") == "note":
            continue
        last[job_id] = row
        for name in _PATH_FIELDS:
            value = row.get(name)
            tree = _child_of(value, roots) if isinstance(value, str) else None
            if tree is not None:
                named.setdefault(tree, set()).add(job_id)
    found = FinishedTrees()
    for tree, jobs in named.items():
        times = [_over_since(last[job], is_alive) for job in jobs]
        if all(ts is not None for ts in times):
            found.last_row_ts[tree] = max(ts for ts in times if ts is not None)
    return found


def _over_since(row: dict[str, object], is_alive: Callable[[int], bool]) -> float | None:
    pid = row.get("pid")
    if row.get("event") not in FINISHED_EVENTS and (not isinstance(pid, int) or is_alive(pid)):
        return None
    try:
        when = datetime.fromisoformat(str(row.get("ts")))
    except ValueError:
        return None
    return when.timestamp() if when.tzinfo is not None else None


def _child_of(value: str, roots: tuple[str, ...]) -> str | None:
    """The direct child of the deepest root that holds `value`, or None (also for a root itself)."""
    path = posixpath.normpath(value)
    root = max((r for r in roots if is_within(path, r)), key=len, default=None)
    if root is None or path == root:
        return None
    return f"{root}/{path[len(root) + 1 :].split('/', 1)[0]}"
