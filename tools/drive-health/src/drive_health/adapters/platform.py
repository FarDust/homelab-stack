"""Operating-system facts: NVMe namespace names on Linux, physical-disk I/O counters on Windows."""

from __future__ import annotations

from pathlib import Path

from drive_health.domain.models import IoCounters


def nvme_namespaces(sys_class: Path = Path("/sys/class/nvme")) -> dict[str, str]:
    """{controller: first namespace block device}, e.g. {"nvme0": "nvme0n1"}."""
    if not sys_class.is_dir():
        return {}
    found: dict[str, str] = {}
    for controller in sys_class.iterdir():
        namespaces = sorted(p.name for p in controller.glob(f"{controller.name}n*"))
        if namespaces:
            found[controller.name] = namespaces[0]
    return found


def windows_io_counters() -> list[IoCounters]:
    import psutil

    # psutil <= 7.2.2 returns seconds here although it documents milliseconds
    # (giampaolo/psutil#3002); pyproject caps the version so an upgrade revisits this.
    return [
        IoCounters(
            name,
            io.read_count,
            io.write_count,
            float(io.read_time),
            float(io.write_time),
            io.read_bytes,
            io.write_bytes,
        )
        for name, io in psutil.disk_io_counters(perdisk=True).items()
    ]
