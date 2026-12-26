"""Linux target inode inventory; statx's mount identity is read through an owned O_PATH fd."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import sys
from collections.abc import Callable
from pathlib import Path, PurePosixPath

from node_retention.adapters.procfs.path_identity import identity, observe_directory
from node_retention.domain.handles import FileIdentity, TargetSnapshot
from node_retention.domain.mountinfo import parse_mountinfo, target_roots


class LinuxTargetInventory:
    def __init__(self, *, clock: Callable[[], float], max_entries: int) -> None:
        if max_entries < 1:
            raise ValueError("target inventory needs a positive entry limit")
        self._clock, self._max = clock, max_entries

    def snapshot(self, target: Path, deadline: float) -> TargetSnapshot:
        if not sys.platform.startswith("linux"):
            raise OSError("target inode inspection needs Linux procfs")
        if not target.is_absolute() or ".." in target.parts or target.resolve(strict=True) != target:
            raise ValueError("inspection target must be absolute and contain no symlink components")
        observed = observe_directory(target, follow_symlinks=False)
        root = observed.file
        mounts = parse_mountinfo(Path("/proc/self/mountinfo").read_text(encoding="utf-8", errors="surrogateescape"))
        selected = [mount for mount in mounts if mount.mount_id == observed.mount_id]
        if len(selected) != 1 or (selected[0].major, selected[0].minor) != (root.major, root.minor):
            raise ValueError("target device and mount identity disagree")
        roots = target_roots(PurePosixPath(str(target)), observed.mount_id, mounts)
        identities: set[FileIdentity] = set()
        records: list[tuple] = []
        pending = [target]
        while pending:
            if self._clock() > deadline:
                raise TimeoutError("target inventory exceeded its observation budget")
            path = pending.pop()
            value = path.lstat()
            key = identity(value)
            identities.add(key)
            records.append((str(path.relative_to(target)), key.major, key.minor, key.inode, value.st_mode,
                            value.st_size, value.st_mtime_ns, value.st_ctime_ns, value.st_nlink))
            if len(records) > self._max:
                raise ValueError("target inventory exceeded its entry limit")
            if stat.S_ISDIR(value.st_mode):
                with os.scandir(path) as children:
                    for child in children:
                        if self._clock() > deadline:
                            raise TimeoutError("target inventory exceeded its observation budget")
                        if len(records) + len(pending) >= self._max:
                            raise ValueError("target inventory exceeded its entry limit")
                        pending.append(Path(child.path))
        if identity(target.stat()) != root:
            raise ValueError("target root changed while its inventory was read")
        fingerprint = hashlib.sha256(json.dumps(sorted(records), ensure_ascii=True).encode()).hexdigest()
        ordered = tuple(sorted(identities, key=lambda item: (item.major, item.minor, item.inode)))
        return TargetSnapshot(target=target, identities=ordered, fingerprint=fingerprint,
                              roots=roots, entries=len(records))
