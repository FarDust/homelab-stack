"""Linux target inode inventory; statx's mount identity is read through an owned O_PATH fd."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import sys
from collections.abc import Callable, Generator, Iterator
from contextlib import ExitStack, closing
from pathlib import Path, PurePosixPath

from node_retention.adapters.procfs.path_identity import PathIdentity, describe_descriptor, identity, observe_directory
from node_retention.domain.handles import FileIdentity, TargetSnapshot
from node_retention.domain.mountinfo import parse_mountinfo, target_roots


def _walk(target: Path, observed: PathIdentity) -> Generator[tuple[Path, os.stat_result], None, None]:
    """Retain one descriptor per active ancestor; never reopen a child by full path."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW
    frames: list[tuple[Path, int, Iterator[os.DirEntry[str]], ExitStack]] = []

    def descend(path: Path, parent: int | None, expected: FileIdentity) -> None:
        with ExitStack() as resources:
            fd = os.open(target if parent is None else path.name, flags, dir_fd=parent)
            resources.callback(os.close, fd)
            if identity(os.fstat(fd)) != expected or (parent is None and describe_descriptor(fd) != observed):
                raise ValueError("directory changed before enumeration")
            children = resources.enter_context(os.scandir(fd))
            frames.append((path, fd, children, resources.pop_all()))

    try:
        descend(Path("."), None, observed.file)
        yield Path("."), os.fstat(frames[0][1])
        while frames:
            path, fd, children, resources = frames[-1]
            entry = next(children, None)
            if entry is None:
                frames.pop()
                resources.close()
                continue
            child = path / entry.name
            value = os.stat(entry.name, dir_fd=fd, follow_symlinks=False)
            yield child, value
            if stat.S_ISDIR(value.st_mode):
                descend(child, fd, identity(value))
    finally:
        while frames:
            frames.pop()[-1].close()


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
        with closing(_walk(target, observed)) as entries:
            for path, value in entries:
                if self._clock() > deadline:
                    raise TimeoutError("target inventory exceeded its observation budget")
                if len(records) >= self._max:
                    raise ValueError("target inventory exceeded its entry limit")
                key = identity(value)
                identities.add(key)
                records.append((str(path), key.major, key.minor, key.inode, value.st_mode,
                                value.st_size, value.st_mtime_ns, value.st_ctime_ns, value.st_nlink))
        if observe_directory(target, follow_symlinks=False) != observed:
            raise ValueError("target root changed while its inventory was read")
        fingerprint = hashlib.sha256(json.dumps(sorted(records), ensure_ascii=True).encode()).hexdigest()
        ordered = tuple(sorted(identities, key=lambda item: (item.major, item.minor, item.inode)))
        return TargetSnapshot(target=target, identities=ordered, fingerprint=fingerprint,
                              roots=roots, entries=len(records))
