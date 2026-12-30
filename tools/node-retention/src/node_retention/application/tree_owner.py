"""Owner and jobs of a tree, from the job ledger and the tree's own `.agent-job` record."""

from __future__ import annotations

from pathlib import PurePosixPath

from node_retention.domain.ports import FileSystem
from node_retention.domain.rules import JOB_PATH_FIELDS, is_within, lane_of, parse_job_record
from node_retention.domain.tree_record import TreeJob

_MAX_JOBS = 20


def owners_and_jobs(path: str, rows: list[dict[str, object]], fs: FileSystem) -> tuple[list[str], list[TreeJob]]:
    """Every lane that named the tree, and its latest jobs. An empty owner list means that nothing names one."""
    jobs: dict[str, TreeJob] = {}
    lanes: set[str] = set()
    # An end row may leave the paths out, so a job that named the tree once keeps its later rows.
    here = [any(_names(row.get(field), path) for field in JOB_PATH_FIELDS) for row in rows]
    ids = {str(row["id"]) for row, named in zip(rows, here, strict=True) if named and row.get("id") and row.get("event") != "note"}
    for row, named in zip(rows, here, strict=True):
        lane = row.get("who")
        if isinstance(lane, str) and lane:
            lanes.add(lane)
        if row.get("event") == "note" or not (named or str(row.get("id")) in ids):
            continue
        job_id = str(row.get("id") or "unknown")
        result = row.get("result")
        jobs.pop(job_id, None)  # keep the order of the last event
        jobs[job_id] = TreeJob(
            id=job_id, who=str(row.get("who") or "unknown"), what=str(row.get("what") or ""),
            last_event=str(row.get("event") or "unknown"), result=None if result is None else str(result),
        )
    owners = {job.who for job in jobs.values()}
    record = fs.read_record(f"{path}/.agent-job")
    if record is not None:
        owners.add(parse_job_record(record)[0] or "")
    if not owners - {"", "unknown"}:
        owners.add(lane_of(PurePosixPath(path).name, lanes) or "")
    return sorted(owners - {"", "unknown"}), list(jobs.values())[-_MAX_JOBS:]


def _names(value: object, path: str) -> bool:
    return isinstance(value, str) and value.startswith("/") and is_within(value.rstrip("/"), path)
