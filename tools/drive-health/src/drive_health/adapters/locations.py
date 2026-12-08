"""Where each physical drive is mounted and how big it is, so a person recognises it: drive letters on Windows,
mount points on Linux.

Keys are the names under which `Drive.block_device` is published (`sda`, `nvme0n1`, `PhysicalDrive3`).
Every failure becomes `DriveHealthError`, so the collector publishes "no data" instead of stopping the run.
"""

from __future__ import annotations

import importlib
import re
import struct
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any

from drive_health.domain import wording
from drive_health.domain.models import DriveHealthError, Placement

Placements = dict[str, Placement]

# mounts nobody looks for when recognising a drive (matched as whole path components)
_HIDDEN_MOUNT_PREFIXES = ("/boot", "/run", "/snap", "/var/snap", "/var/lib/docker", "/var/lib/kubelet")
_MIN_UNLETTERED_BYTES = 2**30  # smaller unlettered volumes are EFI, recovery and reserved partitions
_OCTAL = re.compile(r"\\([0-7]{3})")


def _unescape(field: str) -> str:
    """/proc/mounts octal escapes (backslash 040 is a space); every other character stays as it is."""
    return _OCTAL.sub(lambda m: chr(int(m[1], 8)), field)


def _hidden(mountpoint: str) -> bool:
    return any(mountpoint == p or mountpoint.startswith(p + "/") for p in _HIDDEN_MOUNT_PREFIXES)


def _disks_under(name: str, sys_block: Path) -> set[str]:
    """Whole disks below a block device: a partition's parent, or the members of a device-mapper/MD device."""
    entry = sys_block / name
    if not entry.exists():
        return set()
    slaves = entry / "slaves"
    members = sorted(p.name for p in slaves.iterdir()) if slaves.is_dir() else []
    if members:
        return set().union(*(_disks_under(member, sys_block) for member in members))
    if (entry / "partition").exists():
        return {entry.resolve().parent.name}
    return {name}


def linux_locations(
    mounts: Path = Path("/proc/self/mounts"), sys_block: Path = Path("/sys/class/block"), dev: str = "/dev/"
) -> Placements:
    try:
        lines = mounts.read_text(encoding="utf-8", errors="surrogateescape").splitlines()
        disks = {p.name for p in sys_block.iterdir() if not (p / "partition").exists()}
        found: dict[str, list[str]] = defaultdict(list)
        for line in lines:
            fields = line.split()
            if len(fields) < 2 or not fields[0].startswith(dev):
                continue
            source, mountpoint = Path(_unescape(fields[0])), _unescape(fields[1])
            if _hidden(mountpoint):
                continue
            name = source.resolve().name  # /dev/mapper/vg-lv -> dm-3
            for disk in _disks_under(name, sys_block):
                if mountpoint not in found[disk]:
                    found[disk].append(mountpoint)
    except OSError as exc:
        raise DriveHealthError(f"cannot map mounts to disks through {mounts} and {sys_block}: {exc}") from exc
    return {
        disk: Placement(tuple(sorted(found.get(disk, []), key=lambda p: (len(p), p))), _sysfs_size(sys_block / disk))
        for disk in disks | set(found)
    }


def _sysfs_size(entry: Path) -> int | None:
    """`size` counts 512-byte sectors whatever the drive's sector size (include/linux/blk_types.h)."""
    try:
        return int((entry / "size").read_text(encoding="ascii")) * 512
    except (OSError, ValueError):
        return None


@dataclass(frozen=True)
class Volume:
    disks: tuple[int, ...]
    letter: str | None  # "C:"
    folders: tuple[str, ...]  # mount folders such as "C:\\Data"
    label: str | None
    size_bytes: int


def windows_layout(volumes: Iterable[Volume], sizes: dict[int, int] | None = None) -> Placements:
    """Letters first, then mount folders, then the label of a large volume that has neither."""
    letters: dict[int, list[str]] = defaultdict(list)
    others: dict[int, list[str]] = defaultdict(list)
    for volume in volumes:
        for disk in volume.disks:
            if volume.letter:
                letters[disk].append(volume.letter)
            others[disk].extend(volume.folders)
            if not volume.letter and not volume.folders and volume.label and volume.size_bytes >= _MIN_UNLETTERED_BYTES:
                others[disk].append(wording.unlettered_volume(volume.label))
    sizes = sizes or {}
    return {
        f"PhysicalDrive{disk}": Placement(tuple(sorted(letters[disk]) + others[disk]), sizes.get(disk))
        for disk in sorted(set(letters) | set(others) | set(sizes))
    }


_EXTENT = struct.Struct("<I4xqq")  # DISK_EXTENT: DWORD DiskNumber, padding, LARGE_INTEGER offset and length
_MAX_EXTENTS = 32
# a lettered volume with no disk behind it: ERROR_INVALID_FUNCTION, ERROR_NOT_READY (optical drive without media),
# ERROR_NOT_SUPPORTED
_NO_DISK_ERRORS = frozenset({1, 21, 50})


def disk_numbers(raw: bytes) -> tuple[int, ...]:
    """Disk numbers in a VOLUME_DISK_EXTENTS buffer: DWORD count, 4 bytes padding, then DISK_EXTENT entries."""
    count = struct.unpack_from("<I", raw, 0)[0]
    if 8 + count * _EXTENT.size > len(raw):
        raise DriveHealthError(f"volume spans {count} extents, more than the {len(raw)} byte buffer holds")
    return tuple(_EXTENT.unpack_from(raw, 8 + _EXTENT.size * i)[0] for i in range(count))


def _pywin32(*names: str) -> list[ModuleType]:
    try:
        return [importlib.import_module(name) for name in names]
    except ImportError as exc:
        raise DriveHealthError(f"pywin32 is not installed: {exc}") from exc


def _query(wql: str) -> list[Any]:
    pywintypes, client = _pywin32("pywintypes", "win32com.client")
    try:
        return list(client.GetObject("winmgmts:").ExecQuery(wql))
    except pywintypes.com_error as exc:
        raise DriveHealthError(f"WMI query {wql!r} failed: {exc}") from exc


def windows_volumes() -> list[Volume]:
    """Every volume with the physical disks it spans. Runs without elevation (WMI and a zero-access handle)."""
    pywintypes, win32file, winioctlcon = _pywin32("pywintypes", "win32file", "winioctlcon")
    volumes: list[Volume] = []
    unresolved: list[str] = []
    for item in _query("SELECT DeviceID, Label, DriveLetter, Capacity FROM Win32_Volume"):
        guid_path = item.DeviceID
        try:
            handle = win32file.CreateFile(
                guid_path.rstrip("\\"),
                0,
                win32file.FILE_SHARE_READ | win32file.FILE_SHARE_WRITE,
                None,
                win32file.OPEN_EXISTING,
                0,
                None,
            )
            try:
                ioctl = winioctlcon.IOCTL_VOLUME_GET_VOLUME_DISK_EXTENTS
                raw = win32file.DeviceIoControl(handle, ioctl, None, 8 + _EXTENT.size * _MAX_EXTENTS)
            finally:
                handle.Close()
            paths = win32file.GetVolumePathNamesForVolumeName(guid_path)
        except pywintypes.error as exc:
            if item.DriveLetter and exc.winerror not in _NO_DISK_ERRORS:
                unresolved.append(f"{item.DriveLetter} (error {exc.winerror})")
            continue  # an unlettered volume without a disk (being dismounted, virtual) names nothing a person sees
        folders = tuple(p.rstrip("\\") for p in paths if len(p.rstrip("\\")) > 2)
        volumes.append(Volume(disk_numbers(raw), item.DriveLetter, folders, item.Label, int(item.Capacity or 0)))
    if unresolved or not volumes:
        raise DriveHealthError(f"cannot map volumes to disks: {', '.join(unresolved) or 'no volume resolved'}")
    return volumes


def windows_disk_sizes() -> dict[int, int]:
    """{disk number: bytes} from Win32_DiskDrive, readable without elevation (smartctl then hides the capacity)."""
    return {int(d.Index): int(d.Size) for d in _query("SELECT Index, Size FROM Win32_DiskDrive") if d.Size}


def windows_locations() -> Placements:
    return windows_layout(windows_volumes(), windows_disk_sizes())
