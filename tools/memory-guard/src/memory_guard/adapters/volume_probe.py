"""Fixed volumes: psutil `disk_partitions` marks fixed drives with the `fixed` option on Windows; free and total bytes
come from `GetDiskFreeSpaceExW` as seen by the caller (quota-limited), so both values share one basis."""

from __future__ import annotations

import ctypes
import sys
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import psutil

from memory_guard.domain.errors import ProbeError
from memory_guard.domain.volumes import UnreadableVolume, VolumeReading, VolumeScan

Partitions = Callable[[], list[Any]]
Usage = Callable[[str], Any]


def caller_disk_usage(mountpoint: str) -> SimpleNamespace:
    """`lpFreeBytesAvailableToCaller` and `lpTotalNumberOfBytes` (both caller/quota scoped). Raises OSError."""
    if sys.platform != "win32":
        raise OSError("GetDiskFreeSpaceExW is only available on Windows")
    free_caller, total, _free_volume = ctypes.c_ulonglong(), ctypes.c_ulonglong(), ctypes.c_ulonglong()
    ok = ctypes.WinDLL("kernel32", use_last_error=True).GetDiskFreeSpaceExW(
        ctypes.c_wchar_p(mountpoint), ctypes.byref(free_caller), ctypes.byref(total), ctypes.byref(_free_volume)
    )
    if not ok:
        raise ctypes.WinError(ctypes.get_last_error())
    return SimpleNamespace(free=free_caller.value, total=total.value)


class PsutilVolumeProbe:
    def __init__(self, partitions: Partitions | None = None, usage: Usage | None = None) -> None:
        self._partitions = partitions or (lambda: psutil.disk_partitions(all=False))
        self._usage = usage or caller_disk_usage

    def scan(self) -> VolumeScan:
        try:
            parts = self._partitions()
        except (OSError, psutil.Error) as exc:
            raise ProbeError(f"psutil could not list disk partitions: {exc}") from exc
        readings: list[VolumeReading] = []
        unreadable: list[UnreadableVolume] = []
        for part in parts:
            opts = {o.strip().lower() for o in str(part.opts).split(",")}
            if "fixed" not in opts:
                continue
            volume = str(part.mountpoint).rstrip("\\/").upper()
            try:
                usage = self._usage(part.mountpoint)
                readings.append(VolumeReading(volume, int(usage.free), int(usage.total)))
            except (OSError, psutil.Error, ProbeError) as exc:
                # One bad volume is published as unreadable; it never hides the others.
                unreadable.append(UnreadableVolume(volume, f"{type(exc).__name__}: {exc}"[:200]))
        return VolumeScan(tuple(readings), tuple(unreadable))
