"""Job trees whose root is on a disk: no size cap and no hourly windows, which exist to give memory back.

Decision record: docs/adr/node_disk_retention_adr.md, "Job trees on a disk (0.25.0)".
"""

from __future__ import annotations

from collections.abc import Callable
from fnmatch import fnmatch
from pathlib import PurePosixPath

from node_retention.application.cache_marker import read_cache_marker
from node_retention.application.planning_types import Ports
from node_retention.application.unobserved import unobserved_skip
from node_retention.config import GIB, Settings
from node_retention.domain.errors import IncompleteTreeError
from node_retention.domain.job_trees import NamedTree, named_trees
from node_retention.domain.models import Candidate, Skipped
from node_retention.domain.rules import job_lanes, job_pid, lane_of

DAY = 86400.0
MEMORY_FILESYSTEMS = frozenset({"tmpfs", "ramfs"})


def in_memory(ports: Ports, root: str) -> bool:
    """Only proven memory gets the memory rules; `type_unknown` tells an unknown type apart from a disk."""
    return ports.fs.filesystem_type(root) in MEMORY_FILESYSTEMS


def type_unknown(ports: Ports, root: str) -> bool:
    return ports.fs.filesystem_type(root) is None


def disk_candidates(
    s: Settings, p: Ports, rows: list[dict[str, object]], gate: Callable[[str, str, float], Candidate | None],
    released_cache: Callable[[str], Candidate | None], skipped: list[Skipped],
) -> list[Candidate]:
    root = s.shm_jobs_root.as_posix()
    chosen: list[Candidate] = []
    trees: list[str] = []
    real = p.fs.resolve(root)
    for path in p.fs.children(root):
        if p.fs.resolve(path) != f"{real}/{PurePosixPath(path).name}" or not p.fs.is_dir(path):
            continue
        try:
            marker = read_cache_marker(p.fs, path)
        except IncompleteTreeError as exc:
            skipped.append(unobserved_skip(path, exc))
            continue
        if marker is None:
            trees.append(path)
        elif marker.release_requested and (cand := released_cache(path)) is not None:
            chosen.append(cand)
    if not trees:
        return chosen
    free = p.fs.free_bytes(root)
    if free >= s.job_disk_free_floor_gib * GIB:
        # The trees are not even read: with space to spare there is nothing to decide.
        reason = f"on a disk with {free / GIB:.0f} GiB free, floor {s.job_disk_free_floor_gib:g} GiB: no job tree is judged"
        skipped.append(Skipped(path=root, size_bytes=0, reason=reason))
        return chosen
    known, active = job_lanes(rows, p.procs.is_alive)
    named = named_trees(rows, (root,))
    for path in trees:
        why = _kept(s, p, path, known, active, named)
        if why is not None:
            skipped.append(Skipped(path=path, size_bytes=0, reason=why))
            continue
        reason = f"job over, unused for {s.job_disk_idle_days:g} days, and the disk has {free / GIB:.1f} GiB free"
        cand = gate(path, reason, s.job_disk_idle_days * DAY)
        if cand is not None:
            chosen.append(cand)
    return chosen


def _kept(s: Settings, p: Ports, path: str, known: set[str], active: set[str], named: dict[str, NamedTree]) -> str | None:
    name = PurePosixPath(path).name
    if any(fnmatch(name, pattern) for pattern in s.shm_job_keep_names):
        return "kept by name in the settings"
    pid = job_pid(name)
    if pid is not None and p.procs.is_alive(pid):
        return f"job pid {pid} is alive"
    tree = named.get(path)
    lane = lane_of(name, known)
    if lane in active or (tree is not None and tree.lanes & active):
        return "a lane of the tree has a job running"
    if tree is not None and any(pid is None or p.procs.is_alive(pid) for pid in tree.open_pids):
        return "a job that named the tree is not over"
    if tree is None and lane is None and pid is None:
        return "no ledger job names it, so nothing shows that its work is over"
    return None
