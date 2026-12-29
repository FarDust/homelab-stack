"""Which directories the finished jobs of the ledger named; docs/adr/node_disk_retention_adr.md, "Finished jobs"."""

from __future__ import annotations

import posixpath
from dataclasses import dataclass
from datetime import datetime

from node_retention.domain.rules import FINISHED_EVENTS, JOB_PATH_FIELDS, is_within


@dataclass(frozen=True)
class NamedTree:
    ended_at: float | None  # when the last job that named the tree ended; None while one is not over or its end is unknown
    lanes: frozenset[str]  # every lane whose jobs named it
    open_pids: frozenset[int | None] = frozenset()  # processes of its jobs without a last row `end` or `refused`; None: unknown


def named_trees(rows: list[dict[str, object]], roots: tuple[str, ...]) -> dict[str, NamedTree]:
    """Direct children of `roots` that ledger jobs named, with their lanes and, when every job is over, the last end.

    A job is over when its last row (notes aside) is `end` or `refused`. A job whose process died without such a row ended
    at an unknown time, and so did one whose row has no readable time: their trees are left to the other rules.
    """
    last: dict[str, dict[str, object]] = {}
    named: dict[str, set[str]] = {}
    lanes: dict[str, set[str]] = {}
    for row in rows:
        job_id, who = row.get("id"), row.get("who")
        if not isinstance(job_id, str) or not job_id or row.get("event") == "note":
            continue
        last[job_id] = row
        for name in JOB_PATH_FIELDS:
            value = row.get(name)
            tree = _child_of(value, roots) if isinstance(value, str) else None
            if tree is not None:
                named.setdefault(tree, set()).add(job_id)
                if isinstance(who, str):
                    lanes.setdefault(tree, set()).add(who)
    found: dict[str, NamedTree] = {}
    for tree, jobs in named.items():
        times = [_ended_at(last[job]) for job in jobs]
        known = [ts for ts in times if ts is not None]
        ended_at = max(known) if len(known) == len(times) else None
        still_open = [last[job].get("pid") for job in jobs if last[job].get("event") not in FINISHED_EVENTS]
        found[tree] = NamedTree(
            ended_at=ended_at,
            lanes=frozenset(lanes.get(tree, ())),
            open_pids=frozenset(pid if isinstance(pid, int) else None for pid in still_open),
        )
    return found


def _ended_at(row: dict[str, object]) -> float | None:
    if row.get("event") not in FINISHED_EVENTS:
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
