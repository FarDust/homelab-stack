"""Reproducible build output in idle job dirs without Git.

Decision record: docs/adr/node_disk_retention_adr.md, section "Build output in non-git job dirs". One candidate per
Dart/Flutter project; it lists every path to remove and every artifact kept, so the manifest holds both before
anything is removed.
"""

from __future__ import annotations

import posixpath
from collections.abc import Callable
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from node_retention.application.safety import unsafe_reason
from node_retention.config import Settings
from node_retention.domain.errors import IncompleteTreeError
from node_retention.domain.models import (
    Candidate,
    Category,
    ManifestEntry,
    Outcome,
    OutputPartition,
    ProjectScan,
    Skipped,
)
from node_retention.domain.rules import OUTPUT_NAMES, PROJECT_FILES, is_within, matches_any

if TYPE_CHECKING:
    from node_retention.application.planning_types import Ports

HOUR = 3600.0


class UnobservedBuildOutputs:
    """Default when no adapter is wired: no project is found, so nothing is a candidate."""

    def projects(self, root: str, depth: int, skip_names: list[str]) -> ProjectScan:
        return ProjectScan(projects=[], unlisted=[])

    def partition(self, path: str, protected_globs: list[str]) -> OutputPartition:
        raise IncompleteTreeError("no build output adapter is configured")


def search_roots(settings: Settings) -> list[str]:
    """CI job roots, plus scratch roots that are not kept stores."""
    scratch = (r for r in settings.ci_scratch_roots if r.name not in settings.ci_job_keep_names)
    return list(dict.fromkeys(r.as_posix() for r in (*settings.ci_job_roots, *scratch)))


def _folders(path: str, root: str) -> list[str]:
    """`path` and its ancestors strictly below `root`."""
    chain = []
    while path != root and is_within(path, root):
        chain.append(path)
        path = posixpath.dirname(path)
    return chain


def _held(project: str, root: str, held: set[str]) -> bool:
    """A process path or mount inside the project, or at one of its folders below the root (a job's cwd or mount)."""
    folders = set(_folders(project, root))
    return any(is_within(h, project) or h in folders for h in held)


def _has_repository(ports: Ports, project: str, root: str) -> bool:
    return any(ports.fs.exists(f"{d}/.git") for d in (*_folders(project, root), root))


def _split(ports: Ports, project: str, protected: list[str]) -> OutputPartition:
    paths = (f"{project}/{name}" for name in OUTPUT_NAMES)
    parts = [ports.outputs.partition(p, protected) for p in paths if ports.fs.exists(p) and ports.fs.is_dir(p)]
    return OutputPartition(
        removals=[r for part in parts for r in part.removals],
        kept=[k for part in parts for k in part.kept],
        removable_bytes=sum(part.removable_bytes for part in parts),
        has_repository=any(part.has_repository for part in parts),
    )


class BuildOutputPolicy:
    def __init__(
        self,
        settings: Settings,
        ports: Ports,
        skipped: list[Skipped],
        now: float,
        job_paths: set[str],
        mount_points: set[str],
        held: set[str],
    ) -> None:
        self._s = settings
        self._p = ports
        self._skipped = skipped
        self._now = now
        self._jobs = job_paths
        self._mount_points = mount_points
        self._held = held

    def candidates(self, chosen: list[str], *, on_filesystem: Callable[[str], bool] | None = None) -> list[Candidate]:
        """One candidate per eligible project; `chosen` are paths other rules already remove."""
        s = self._s
        if not s.build_output_enabled:
            return []
        found: dict[str, Candidate] = {}
        for root in search_roots(s):
            if on_filesystem is not None and not on_filesystem(root):
                continue
            try:
                scan = self._p.outputs.projects(root, s.build_output_depth, s.ci_job_keep_names)
            except IncompleteTreeError as exc:
                self._keep(root, str(exc))
                continue
            for folder in scan.unlisted:
                self._keep(folder, "folder cannot be listed")
            for project in scan.projects:
                if project == root or project in found or any(is_within(project, c) for c in chosen):
                    continue
                if on_filesystem is not None and not on_filesystem(project):
                    continue
                try:
                    cand = self._judge(project, root)
                except IncompleteTreeError as exc:
                    self._keep(project, str(exc))
                    continue
                if cand is not None:
                    found[project] = cand
        return list(found.values())

    def _keep(self, path: str, why: str, size: int = 0) -> None:
        self._skipped.append(Skipped(path=path, size_bytes=size, reason=f"build output: {why}"))

    def _judge(self, project: str, root: str) -> Candidate | None:
        s, p = self._s, self._p
        if matches_any(project, s.protected_globs) or _has_repository(p, project, root):
            return None  # Git work trees belong to the custody rules
        unsafe = unsafe_reason(s, p.fs, project, self._jobs, self._mount_points, whole_path_resolves=True)
        if unsafe is not None:
            self._keep(project, unsafe[1])
            return None
        stats = p.fs.stats(project)
        age = max(0.0, self._now - stats.newest_mtime)
        if age < s.build_output_idle_hours * HOUR:
            self._keep(project, f"written less than {s.build_output_idle_hours:g} h ago")
        elif self._now - stats.newest_ts < s.idle_hours * HOUR:
            self._keep(project, f"used less than {s.idle_hours:g} h ago")
        elif stats.has_socket:
            self._keep(project, "holds a Unix socket")
        elif _held(project, root, self._held):
            self._keep(project, "open by a process or mounted into a container")
        else:
            split = _split(p, project, s.protected_globs)
            if split.has_repository:
                self._keep(project, "holds a Git repository", split.removable_bytes)
            elif split.removable_bytes < s.build_output_min_mib * 1024**2:
                self._keep(project, f"under {s.build_output_min_mib} MiB", split.removable_bytes)
            else:
                return Candidate(
                    category=Category.BUILD_OUTPUT,
                    action="prune_build_output",
                    path=project,
                    size_bytes=split.removable_bytes,
                    age_seconds=age,
                    min_idle_seconds=s.idle_hours * HOUR,
                    reason=(
                        f"build output of {PurePosixPath(project).name} rebuildable from {PROJECT_FILES[1]}, no Git, "
                        f"not written for {s.build_output_idle_hours:g} h"
                    ),
                    activity_baseline_ts=stats.newest_mtime,
                    removals=split.removals,
                    kept=split.kept,
                )
        return None


def _used(ports: Ports, entry: ManifestEntry) -> bool:
    """True, recording why, when the project was written or read since the plan or holds a socket."""
    c = entry.candidate
    stats = ports.fs.stats(c.path)
    written = c.activity_baseline_ts is None or stats.newest_mtime > c.activity_baseline_ts
    if written or ports.clock.now() - stats.newest_ts < c.min_idle_seconds:
        entry.outcome, entry.detail = Outcome.SKIPPED_RECENT, "used since the plan was made"
    elif stats.has_socket:
        entry.outcome, entry.detail = Outcome.SKIPPED_UNSAFE, "holds a Unix socket"
    else:
        return False
    return True


def prune_build_output(settings: Settings, ports: Ports, entry: ManifestEntry, unsafe: Callable[[], bool]) -> None:
    """Re-check the project, then remove only what the manifest lists and a fresh split still calls removable.

    `unsafe` re-reads path safety and the job ledger, and records why when the project must stay.
    """
    c, p = entry.candidate, ports
    root = next((r for r in search_roots(settings) if c.path != r and is_within(c.path, r)), None)
    if root is None or not p.fs.exists(c.path):
        entry.outcome = Outcome.SKIPPED_MISSING
        return
    if _has_repository(p, c.path, root) or not all(p.fs.exists(f"{c.path}/{name}") for name in PROJECT_FILES):
        entry.outcome, entry.detail = (
            Outcome.SKIPPED_UNREPRODUCIBLE_SOURCE,
            "lock file gone or a Git work tree appeared",
        )
        return
    if _used(p, entry):
        return
    split = _split(p, c.path, settings.protected_globs)
    if split.has_repository:
        entry.outcome, entry.detail = Outcome.SKIPPED_UNSAFE, "holds a Git repository"
        return
    if _held(c.path, root, p.procs.open_paths()):
        entry.outcome = Outcome.SKIPPED_OPEN
        return
    if _held(c.path, root, p.docker.mount_sources()):
        entry.outcome = Outcome.SKIPPED_MOUNTED
        return
    # The scans take time: a job that started, or a write that finished, meanwhile keeps the project.
    if unsafe() or _used(p, entry):
        return
    helped = False
    for target in sorted(set(c.removals) & set(split.removals)):
        if not p.fs.exists(target):
            continue  # someone else removed it since the split
        size = p.fs.stats(target).size_bytes
        # Removal rewrites the parent's mtime, which would make every folder above look freshly used to the
        # other age rules; put it back.
        parent = posixpath.dirname(target)
        before = p.fs.times(parent)
        try:
            p.fs.remove(target)
        except PermissionError:
            # Job containers leave root-owned files behind; a one-shot helper container removes them.
            p.docker.remove_path_as_root(target)
            helped = True
        if p.fs.exists(target):
            entry.outcome, entry.detail = Outcome.FAILED, f"path still exists after removal: {target}"
            return
        entry.freed_bytes += size
        try:
            p.fs.set_times(parent, before)
        except PermissionError:
            pass  # a folder owned by another user keeps its new mtime, which only delays the age rules
    lost = [k for k in c.kept if not p.fs.exists(k)]
    if lost:
        entry.outcome, entry.detail = Outcome.FAILED, f"kept artifacts are missing: {', '.join(lost)}"
        return
    entry.outcome = Outcome.DELETED
    entry.detail = f"{len(c.kept)} artifact(s) verified present" + (
        "; used the root helper container" if helped else ""
    )
