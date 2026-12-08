"""Where each physical drive is mounted and how big it is, so a person recognises it: drive letters on Windows,
mount points on Linux.

Keys are the names under which `Drive.block_device` is published (`sda`, `nvme0n1`, `PhysicalDrive3`).
"""

from __future__ import annotations

import struct
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from drive_health.domain.models import DriveHealthError, Placement

Placements = dict[str, Placement]

# mounts nobody looks for when recognising a drive
_HIDDEN_MOUNT_PREFIXES = ("/boot", "/run", "/snap", "/var/snap", "/var/lib/docker", "/var/lib/kubelet")
_MIN_UNLETTERED_BYTES = 2**30  # smaller unlettered volumes are EFI, recovery and reserved partitions


def _unescape(field: str) -> str:
    """/proc/mounts octal escapes: `\\040` is a space."""
    return field.encode().decode("unicode_escape") if "\\" in field else field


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
        lines = mounts.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise DriveHealthError(f"cannot read {mounts}: {exc}") from exc
    found: dict[str, list[str]] = defaultdict(list)
    for line in lines:
        fields = line.split()
        if len(fields) < 2 or not fields[0].startswith(dev):
            continue
        source, mountpoint = Path(_unescape(fields[0])), _unescape(fields[1])
        if mountpoint != "/" and mountpoint.startswith(_HIDDEN_MOUNT_PREFIXES):
            continue
        try:
            name = source.resolve().name  # /dev/mapper/vg-lv -> dm-3
        except OSError:
            continue
        for disk in _disks_under(name, sys_block):
            if mountpoint not in found[disk]:
                found[disk].append(mountpoint)
    disks = {p.name for p in sys_block.iterdir() if not (p / "partition").exists()} if sys_block.is_dir() else set()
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
    folders: tuple[str, ...]  # mount folders such as "C:\\AppData"
    label: str | None
    size_bytes: int


def windows_layout(volumes: Iterable[Volume], sizes: dict[int, int] | None = None) -> Placements:
    """Letters first, then mount folders, then the label of a large unlettered volume."""
    letters: dict[int, list[str]] = defaultdict(list)
    others: dict[int, list[str]] = defaultdict(list)
    for volume in volumes:
        for disk in volume.disks:
            if volume.letter:
                letters[disk].append(volume.letter)
            elif volume.folders:
                others[disk].extend(volume.folders)
            elif volume.label and volume.size_bytes >= _MIN_UNLETTERED_BYTES:
                others[disk].append(f"{volume.label} (sin letra)")
    sizes = sizes or {}
    return {
        f"PhysicalDrive{disk}": Placement(tuple(sorted(letters[disk]) + others[disk]), sizes.get(disk))
        for disk in sorted(set(letters) | set(others) | set(sizes))
    }


def windows_volumes() -> list[Volume]:
    """Every volume with the physical disks it spans. Runs without elevation (WMI and a zero-access handle)."""
    import pywintypes
    import win32file
    import winioctlcon

    volumes: list[Volume] = []
    query = "SELECT DeviceID, Label, DriveLetter, Capacity FROM Win32_Volume"
    for item in _wmi().ExecQuery(query):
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
                raw = win32file.DeviceIoControl(handle, ioctl, None, 8 + 24 * 32)
            finally:
                handle.Close()
            paths = win32file.GetVolumePathNamesForVolumeName(guid_path)
        except pywintypes.error:
            continue  # optical drive without media, or a volume being dismounted: it has no disk to name
        count = struct.unpack_from("<I", raw, 0)[0]
        disks = tuple(struct.unpack_from("<Iqq", raw, 8 + 24 * i)[0] for i in range(count))
        letter = item.DriveLetter
        folders = tuple(p.rstrip("\\") for p in paths if len(p.rstrip("\\")) > 2)
        volumes.append(Volume(disks, letter, folders, item.Label, int(item.Capacity or 0)))
    return volumes


def _wmi():
    import pywintypes
    import win32com.client

    try:
        return win32com.client.GetObject("winmgmts:")
    except pywintypes.com_error as exc:
        raise DriveHealthError(f"WMI is not available: {exc}") from exc


def windows_disk_sizes() -> dict[int, int]:
    """{disk number: bytes} from Win32_DiskDrive, readable without elevation (smartctl then hides the capacity)."""
    return {int(d.Index): int(d.Size) for d in _wmi().ExecQuery("SELECT Index, Size FROM Win32_DiskDrive") if d.Size}


def windows_locations() -> Placements:
    return windows_layout(windows_volumes(), windows_disk_sizes())
