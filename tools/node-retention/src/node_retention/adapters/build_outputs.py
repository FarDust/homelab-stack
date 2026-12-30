"""Find Dart/Flutter build output on the local filesystem and split it into removable parts and kept artifacts."""

from __future__ import annotations

import os
import stat

from node_retention.adapters.content_digest import content_sha256
from node_retention.domain.errors import IncompleteTreeError
from node_retention.domain.models import OutputPartition, ProjectScan
from node_retention.domain.protection import ProtectedData
from node_retention.domain.rules import OUTPUT_NAMES, PROJECT_FILES, is_kept_artifact, matches_any


def _encodable(name: str) -> bool:
    """False for names with undecodable bytes: the manifest is UTF-8 JSON and could not record them."""
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _entries(path: str) -> list[os.DirEntry[str]]:
    try:
        with os.scandir(path) as it:
            return sorted(it, key=lambda e: e.name)
    except OSError as exc:
        raise IncompleteTreeError(f"cannot list directory: {path}") from exc


class LocalBuildOutputs:
    def __init__(self, protected: ProtectedData) -> None:
        self._protected = protected

    def projects(self, root: str, depth: int, skip_names: list[str]) -> ProjectScan:
        if not os.path.isdir(root) or os.path.islink(root):
            return ProjectScan(projects=[], unlisted=[])
        found: list[str] = []
        unlisted: list[str] = []
        stack = [(root, 0)]
        while stack:
            current, level = stack.pop()
            try:
                entries = _entries(current)
            except IncompleteTreeError:
                if current == root:
                    raise
                unlisted.append(current)  # one unreadable folder must not hide the rest of the root
                continue
            names = {e.name for e in entries}
            dirs = [e for e in entries if e.is_dir(follow_symlinks=False)]
            is_project = all(name in names for name in PROJECT_FILES)
            if is_project and any(e.name in OUTPUT_NAMES for e in dirs):
                found.append(current)
            if level >= depth:
                continue
            for entry in dirs:
                hidden = entry.name.startswith(".")
                if (
                    hidden
                    or entry.name in skip_names
                    or not _encodable(entry.name)
                    or (is_project and entry.name in OUTPUT_NAMES)
                ):
                    continue
                stack.append((entry.path, level + 1))
        # Parents first: removing a parent's output never touches a nested project.
        return ProjectScan(projects=sorted(found), unlisted=sorted(unlisted))

    def partition(self, path: str, protected_globs: list[str]) -> OutputPartition:
        removals: list[str] = []
        kept: list[str] = []
        sizes: list[int] = []
        seen: set[tuple[int, int]] = set()
        repository = False

        def walk(current: str, relative: str) -> tuple[bool, int]:
            """(holds something kept, removable bytes) of `current`; appends removals of a partly kept directory."""
            nonlocal repository
            try:
                st = os.lstat(current)
            except OSError as exc:
                raise IncompleteTreeError(f"cannot stat entry: {current}") from exc
            if not _encodable(os.path.basename(current)):
                raise IncompleteTreeError(f"a name is not UTF-8 below {os.path.dirname(current)!a}")
            repository = repository or os.path.basename(current) == ".git"
            size = st.st_blocks * 512
            if stat.S_ISREG(st.st_mode) and st.st_nlink > 1:
                if (st.st_dev, st.st_ino) in seen:
                    size = 0
                seen.add((st.st_dev, st.st_ino))
            is_dir = stat.S_ISDIR(st.st_mode)
            if self._protected.entry(current, is_dir=is_dir, size_bytes=st.st_size, digest=content_sha256) is not None:
                kept.append(current)
                return True, 0
            if matches_any(current, protected_globs) or is_kept_artifact(relative, is_dir=stat.S_ISDIR(st.st_mode)):
                kept.append(current)
                return True, 0
            if not stat.S_ISDIR(st.st_mode):
                return False, size
            entries = _entries(current)
            if self._protected.whole_folder(current, (entry.name for entry in entries)) is not None:
                kept.append(current)
                return True, 0
            # A bare repository has no `.git` entry; its refs may be the only copy (as in `git_custody`).
            folders = {e.name for e in entries if e.is_dir(follow_symlinks=False)}
            repository = repository or ({"objects", "refs"} <= folders and any(e.name == "HEAD" for e in entries))
            children = [(e.path, *walk(e.path, f"{relative}/{e.name}")) for e in entries]
            if not any(holds for _, holds, _ in children):
                return False, size + sum(child_size for _, _, child_size in children)
            for child, holds, child_size in children:
                if not holds:
                    removals.append(child)
                    sizes.append(child_size)
            return True, 0

        holds, total = walk(path, os.path.basename(path))
        if not holds:
            removals, sizes = [path], [total]
        return OutputPartition(
            removals=sorted(removals), kept=sorted(kept), removable_bytes=sum(sizes), has_repository=repository
        )
