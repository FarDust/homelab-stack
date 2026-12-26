"""Observe the kernel path identity through an owned O_PATH descriptor, without opening file contents."""

import os
from dataclasses import dataclass
from pathlib import Path

from node_retention.domain.handles import FileIdentity


def identity(value: os.stat_result) -> FileIdentity:
    return FileIdentity(major=os.major(value.st_dev), minor=os.minor(value.st_dev), inode=value.st_ino)


@dataclass(frozen=True)
class PathIdentity:
    file: FileIdentity
    mount_id: int


def describe_descriptor(fd: int) -> PathIdentity:
    file = identity(os.fstat(fd))
    info = Path(f"/proc/self/fdinfo/{fd}").read_text(encoding="ascii")
    mounts = [int(line.split(":", 1)[1]) for line in info.splitlines() if line.startswith("mnt_id:")]
    if len(mounts) != 1 or mounts[0] < 1:
        raise ValueError("path mount identity could not be established")
    return PathIdentity(file=file, mount_id=mounts[0])


def observe_directory(path: Path, *, follow_symlinks: bool) -> PathIdentity:
    flags = os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC
    if not follow_symlinks:
        flags |= os.O_NOFOLLOW
    fd = os.open(path, flags)
    try:
        return describe_descriptor(fd)
    finally:
        os.close(fd)
