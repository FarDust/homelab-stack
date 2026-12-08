"""Find Dart/Flutter build output on the local filesystem and split it into removable parts and kept artifacts."""

from __future__ import annotations

import os
import stat

from node_retention.domain.errors import IncompleteTreeError
from node_retention.domain.models import OutputPartition
from node_retention.domain.rules import OUTPUT_NAMES, PROJECT_FILES, is_kept_artifact


def _entries(path: str) -> list[os.DirEntry[str]]:
    try:
        with os.scandir(path) as it:
            return sorted(it, key=lambda e: e.name)
    except OSError as exc:
        raise IncompleteTreeError(f"cannot list directory: {path}") from exc


class LocalBuildOutputs:
    def projects(self, root: str, depth: int, skip_names: list[str]) -> list[str]:
        if not os.path.isdir(root) or os.path.islink(root):
            return []
        found: list[str] = []
        stack = [(root, 0)]
        while stack:
            current, level = stack.pop()
            entries = _entries(current)
            names = {e.name for e in entries}
            dirs = [e for e in entries if e.is_dir(follow_symlinks=False)]
            is_project = all(name in names for name in PROJECT_FILES)
            if is_project and any(e.name in OUTPUT_NAMES for e in dirs):
                found.append(current)
            if level >= depth:
                continue
            for entry in dirs:
                hidden = entry.name.startswith(".")
                if hidden or entry.name in skip_names or (is_project and entry.name in OUTPUT_NAMES):
                    continue
                stack.append((entry.path, level + 1))
        # Parents first: removing a parent's output never touches a nested project.
        return sorted(found)

    def partition(self, path: str) -> OutputPartition:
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
            repository = repository or os.path.basename(current) == ".git"
            size = st.st_blocks * 512
            if stat.S_ISREG(st.st_mode) and st.st_nlink > 1:
                if (st.st_dev, st.st_ino) in seen:
                    size = 0
                seen.add((st.st_dev, st.st_ino))
            if is_kept_artifact(relative, is_dir=stat.S_ISDIR(st.st_mode)):
                kept.append(current)
                return True, 0
            if not stat.S_ISDIR(st.st_mode):
                return False, size
            children = [(e.path, *walk(e.path, f"{relative}/{e.name}")) for e in _entries(current)]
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
