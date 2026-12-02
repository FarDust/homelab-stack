"""Fixed volumes through psutil: `disk_partitions` marks fixed drives with the `fixed` option on Windows, and
`disk_usage` reads GetDiskFreeSpaceEx (free bytes available to the caller)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import psutil

from memory_guard.domain.errors import ProbeError
from memory_guard.domain.volumes import UnreadableVolume, VolumeReading, VolumeScan

Partitions = Callable[[], list[Any]]
Usage = Callable[[str], Any]


class PsutilVolumeProbe:
    def __init__(self, partitions: Partitions | None = None, usage: Usage | None = None) -> None:
        self._partitions = partitions or (lambda: psutil.disk_partitions(all=False))
        self._usage = usage or psutil.disk_usage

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
            except (OSError, psutil.Error) as exc:
                unreadable.append(UnreadableVolume(volume, f"{type(exc).__name__}: {exc}"[:200]))
                continue
            readings.append(VolumeReading(volume, int(usage.free), int(usage.total)))
        return VolumeScan(tuple(readings), tuple(unreadable))
