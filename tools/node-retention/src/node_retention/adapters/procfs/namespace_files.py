"""Classify a verified nsfs file with the kernel metadata ioctl; entering a namespace is not needed."""

import os
import stat
from contextlib import ExitStack
from pathlib import Path

from node_retention.adapters.procfs.path_identity import describe_descriptor
from node_retention.domain.handles import MountRecord

# Linux UAPI values; sources and scope are recorded in docs/adr/node_namespace_handle_inspection_adr.md.
_NS_GET_NSTYPE = 0xB703
_MOUNT_NAMESPACE = 0x00020000
_OTHER_NAMESPACES = frozenset({0x02000000, 0x04000000, 0x08000000, 0x10000000, 0x20000000, 0x40000000, 0x00000080})


def inspect_namespace_file(mount: MountRecord, root: Path) -> str | None:
    import fcntl

    if mount.filesystem != "nsfs":
        raise ValueError("namespace-file inspection requires a verified nsfs mount record")
    path = root / str(mount.point).lstrip("/")
    with ExitStack() as descriptors:
        anchor = os.open(path, os.O_PATH | os.O_CLOEXEC)
        descriptors.callback(os.close, anchor)
        observed = describe_descriptor(anchor)
        if (observed.mount_id != mount.mount_id
                or (observed.file.major, observed.file.minor) != (mount.major, mount.minor)
                or not stat.S_ISREG(os.fstat(anchor).st_mode)):
            raise ValueError("namespace-file path does not match the observed nsfs mount")
        # Reopen the proven held object, rather than a path that could have been overmounted since O_PATH.
        fd = os.open(f"/proc/self/fd/{anchor}", os.O_RDONLY | os.O_CLOEXEC | os.O_NONBLOCK)
        descriptors.callback(os.close, fd)
        kind = fcntl.ioctl(fd, _NS_GET_NSTYPE)
        if kind == _MOUNT_NAMESPACE:
            return f"mnt:[{observed.file.inode}]"
        if kind not in _OTHER_NAMESPACES:
            raise ValueError("namespace-file kind is not supported by this observation contract")
        return None
