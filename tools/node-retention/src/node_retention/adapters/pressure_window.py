"""Capture Linux swap and disk counters over a common measured interval."""
import os
import re
from dataclasses import dataclass
from pathlib import Path
from time import monotonic, sleep

import psutil

from node_retention.domain.pressure_window import (
    CounterSnapshot,
    DiskCounters,
    PressureUnknown,
    PressureWindow,
    calculate_window,
)


@dataclass(frozen=True)
class FinalPressure:
    observed_monotonic: float
    window: PressureWindow
    memory_some: float
    cpu_some: float
    io_full: float
    headroom_kb: int
    swap_free_kb: int
    shm_used_kb: int
    shm_free_kb: int


def _read_numbers(path: Path, required: set[str], *, units_kb: bool = False) -> dict[str, int]:
    result = {}
    for line in path.read_text(encoding="ascii").splitlines():
        for name in required:
            if not re.match(rf"^{re.escape(name)}(?=[:\s]|$)", line):
                continue
            suffix = r":\s+([0-9]+)\s+kB" if units_kb else r"\s+([0-9]+)"
            match = re.fullmatch(re.escape(name) + suffix, line)
            if name in result or match is None:
                raise PressureUnknown(f"malformed or duplicate {name}")
            result[name] = int(match.group(1))
    if result.keys() != required:
        raise PressureUnknown(f"missing required fields in {path}")
    return result


def _psi(path: Path, category: str) -> float:
    pattern = re.compile(r"^(some|full) avg10=([0-9]{1,3}\.[0-9]{2}) avg60=([0-9]{1,3}\.[0-9]{2}) avg300=([0-9]{1,3}\.[0-9]{2}) total=([0-9]+)$")
    lines = [line for line in path.read_text(encoding="ascii").splitlines() if line.startswith(category + " ")]
    if len(lines) != 1 or (match := pattern.fullmatch(lines[0])) is None or match.group(1) != category:
        raise PressureUnknown(f"malformed or duplicate {category} PSI")
    averages = [float(match.group(i)) for i in (2, 3, 4)]
    if any(not 0 <= value <= 100 for value in averages):
        raise PressureUnknown("invalid PSI value")
    return averages[0]


def _counters(devices: set[str]) -> CounterSnapshot:
    start = monotonic()
    vm = _read_numbers(Path("/proc/vmstat"), {"pswpin", "pswpout"})
    disks = psutil.disk_io_counters(perdisk=True, nowrap=False)
    if disks is None or not devices.issubset(disks):
        raise PressureUnknown("required block-device counters unavailable")
    selected = {name: DiskCounters(disks[name].read_count, disks[name].write_count, disks[name].read_time, disks[name].write_time) for name in devices}
    end = monotonic()
    if end - start > 0.5:
        raise PressureUnknown("counter capture exceeded skew budget")
    return CounterSnapshot(end, vm["pswpin"], vm["pswpout"], selected)


def sample_pressure(devices: set[str]) -> FinalPressure:
    if not devices:
        raise PressureUnknown("at least the swap block device is required")
    try:
        first = _counters(devices)
        sleep(5)
        last = _counters(devices)
        window = calculate_window(first, last, devices)
        memory = _read_numbers(Path("/proc/meminfo"), {"MemAvailable", "SReclaimable", "SwapFree"}, units_kb=True)
        stat = os.statvfs("/dev/shm")
        result = FinalPressure(last.monotonic, window, _psi(Path("/proc/pressure/memory"), "some"), _psi(Path("/proc/pressure/cpu"), "some"), _psi(Path("/proc/pressure/io"), "full"), memory["MemAvailable"] - memory["SReclaimable"], memory["SwapFree"], (stat.f_blocks - stat.f_bfree) * stat.f_frsize // 1024, stat.f_bavail * stat.f_frsize // 1024)
        if monotonic() - last.monotonic > 0.5:
            raise PressureUnknown("final pressure capture is stale")
        return result
    except (OSError, ValueError) as exc:
        if isinstance(exc, PressureUnknown):
            raise
        raise PressureUnknown("host pressure capture failed") from exc
