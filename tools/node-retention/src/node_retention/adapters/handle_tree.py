"""Linux target inode inventory; statx's mount identity is read through an owned O_PATH fd."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import sys
from collections.abc import Callable, Generator, Iterator
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path, PurePosixPath

from node_retention.adapters.procfs.path_identity import PathIdentity, describe_descriptor, identity
from node_retention.domain.handles import FileIdentity, TargetSnapshot
from node_retention.domain.mountinfo import parse_mountinfo, target_roots


@contextmanager
def _root(target: Path) -> Iterator[int]:
    """Resolve from / without following any intermediate symlink, including loops."""
    if not target.is_absolute() or ".." in target.parts:
        raise ValueError("inspection target must be absolute and contain no symlink components")
    flags = os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW
    fd = os.open("/", flags | os.O_PATH)
    try:
        for name in target.parts[1:]:
            try:
                child = os.open(name, flags | os.O_PATH, dir_fd=fd)
            except NotADirectoryError as exc:
                raise ValueError("target component is a symlink or not a directory") from exc
            previous, fd = fd, child
            os.close(previous)
        yield fd
    finally:
        os.close(fd)


def _walk(root_fd: int, observed: PathIdentity) -> Generator[tuple[Path, os.stat_result], None, None]:
    """Retain one descriptor per active ancestor; never reopen a child by full path."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW
    frames: list[tuple[Path, int, Iterator[os.DirEntry[str]], ExitStack]] = []

    def descend(path: Path, parent: int | None, expected: FileIdentity) -> None:
        with ExitStack() as resources:
            fd = os.open("." if parent is None else path.name, flags, dir_fd=root_fd if parent is None else parent)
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
        with _root(target) as root_fd:
            return self._snapshot(target, deadline, root_fd)

    def _snapshot(self, target: Path, deadline: float, root_fd: int) -> TargetSnapshot:
        observed = describe_descriptor(root_fd)
        root = observed.file
        mounts = parse_mountinfo(Path("/proc/self/mountinfo").read_text(encoding="utf-8", errors="surrogateescape"))
        selected = [mount for mount in mounts if mount.mount_id == observed.mount_id]
        if len(selected) != 1 or (selected[0].major, selected[0].minor) != (root.major, root.minor):
            raise ValueError("target device and mount identity disagree")
        roots = target_roots(PurePosixPath(str(target)), observed.mount_id, mounts)
        identities: set[FileIdentity] = set()
        records: list[tuple] = []
        with closing(_walk(root_fd, observed)) as entries:
            for path, value in entries:
                if self._clock() > deadline:
                    raise TimeoutError("target inventory exceeded its observation budget")
                if len(records) >= self._max:
                    raise ValueError("target inventory exceeded its entry limit")
                key = identity(value)
                identities.add(key)
                records.append((str(path), key.major, key.minor, key.inode, value.st_mode,
                                value.st_size, value.st_mtime_ns, value.st_ctime_ns, value.st_nlink))
        with _root(target) as current:
            if describe_descriptor(current) != observed:
                raise ValueError("target root changed while its inventory was read")
        fingerprint = hashlib.sha256(json.dumps(sorted(records), ensure_ascii=True).encode()).hexdigest()
        ordered = tuple(sorted(identities, key=lambda item: (item.major, item.minor, item.inode)))
        return TargetSnapshot(target=target, identities=ordered, fingerprint=fingerprint,
                              roots=roots, entries=len(records))
