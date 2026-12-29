"""Whether a released tmpfs tree may go now; docs/adr/node_disk_retention_adr.md, "Released tmpfs trees (0.24.0)"."""

from __future__ import annotations

import re
from pathlib import PurePosixPath

from node_retention.domain.job_trees import named_trees
from node_retention.domain.models import TreeStats
from node_retention.domain.ports import FileSystem, Processes
from node_retention.domain.rules import job_lanes


def why_kept(
    path: str, stats: TreeStats, checked: float, commit: str | None, rows: list[dict[str, object]], fs: FileSystem, procs: Processes
) -> str | None:
    """Why the release does not hold for this tree, or None. Asked in the plan and again just before the removal."""
    # The change time as well: a copy, an unpacked archive or a rename can bring an old write time with it.
    if max(stats.newest_mtime, stats.newest_ctime) >= checked:
        return "changed since it was released"
    head = (fs.read_record(f"{path}/verified.git/HEAD") or "").strip()
    if commit is not None and re.fullmatch(r"[0-9a-f]{40}", head) and head != commit:
        return "its repository holds another commit than the release names"
    _, active = job_lanes(rows, procs.is_alive)
    named = named_trees(rows, (PurePosixPath(path).parent.as_posix(),)).get(path)
    if named is not None and named.lanes & active:
        return "a lane that named it has a job running"
    if named is not None and any(pid is None or procs.is_alive(pid) for pid in named.open_pids):
        return "a job that named it is not over"
    return None
