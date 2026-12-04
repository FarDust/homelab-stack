"""Linux mountinfo decoding and filesystem-root matching, without filesystem access."""

from __future__ import annotations

import re
from pathlib import PurePosixPath

from node_retention.domain.handles import MountRecord, TargetRoot

_ESCAPE = re.compile(r"\\([0-7]{3})")
_NAMESPACE_ROOT = re.compile(r"([a-z_]+):\[(\d+)\]$")


def _path(value: str) -> PurePosixPath:
    path = PurePosixPath(_ESCAPE.sub(lambda match: chr(int(match[1], 8)), value))
    if not path.is_absolute() or ".." in path.parts or "\x00" in str(path):
        raise ValueError("mountinfo contains an unnormalized path")
    return path


def parse_mountinfo(text: str) -> tuple[MountRecord, ...]:
    result: list[MountRecord] = []
    seen: set[int] = set()
    for line in text.splitlines():
        fields = line.split()
        try:
            separator = fields.index("-")
            if separator < 6 or len(fields) < separator + 4:
                raise ValueError("incomplete mountinfo row")
            major, minor = (int(item) for item in fields[2].split(":"))
            filesystem = fields[separator + 1]
            root = (PurePosixPath(fields[3]) if filesystem == "nsfs" and _NAMESPACE_ROOT.fullmatch(fields[3])
                    else _path(fields[3]))
            mount = MountRecord(
                mount_id=int(fields[0]), parent_id=int(fields[1]), major=major, minor=minor,
                root=root, point=_path(fields[4]), filesystem=filesystem,
                options=tuple((*fields[5].split(","), *fields[separator + 3].split(","))),
            )
        except (IndexError, ValueError) as exc:
            raise ValueError("invalid or incomplete mountinfo") from exc
        if mount.mount_id in seen:
            raise ValueError("duplicate mount identity")
        seen.add(mount.mount_id)
        result.append(mount)
    if not result:
        raise ValueError("empty mount namespace table")
    return tuple(result)


def target_roots(target: PurePosixPath, mount_id: int, mounts: tuple[MountRecord, ...]) -> tuple[TargetRoot, ...]:
    matches = [mount for mount in mounts if mount.mount_id == mount_id]
    if len(matches) != 1:
        raise ValueError("target mount identity is absent from mountinfo")
    mount = matches[0]
    if not target.is_relative_to(mount.point):
        raise ValueError("target mount identity contradicts its visible mount point")
    root = mount.root / target.relative_to(mount.point)
    roots = {TargetRoot(major=mount.major, minor=mount.minor, root=root, view=target)}
    for child in mounts:
        if child.point.is_relative_to(target):
            roots.add(TargetRoot(major=child.major, minor=child.minor, root=child.root, view=child.point))
    return tuple(sorted(roots, key=lambda item: (item.major, item.minor, str(item.root), str(item.view))))


def references_target(mount: MountRecord, roots: tuple[TargetRoot, ...]) -> bool:
    for root in roots:
        if (mount.major, mount.minor) != (root.major, root.minor):
            continue
        if mount.root.is_relative_to(root.root):
            return True
        if root.root.is_relative_to(mount.root) and mount.point / root.root.relative_to(mount.root) != root.view:
            return True
    return False


def pinned_mount_namespace(mount: MountRecord) -> str | None:
    if mount.filesystem != "nsfs":
        return None
    match = _NAMESPACE_ROOT.fullmatch(str(mount.root))
    if match is None:
        raise ValueError("namespace-file mount does not reveal its namespace kind and identity")
    kind = match[1]
    if kind == "mnt":
        return str(mount.root)
    if kind not in {"net", "pid", "user", "uts", "ipc", "cgroup", "time"}:
        raise ValueError("namespace-file mount has an unsupported namespace kind")
    return None
