"""Prometheus exposition of one collection, rendered by the maintained client library."""

from __future__ import annotations

from prometheus_client import CollectorRegistry, Gauge

from drive_health.domain.assessment import assess
from drive_health.domain.models import Drive, IoCounters, ReadFailure

_LABELS = ("host", "device", "block_device", "model", "serial")


class _Families:
    def __init__(self, registry: CollectorRegistry) -> None:
        self._registry = registry
        self._gauges: dict[str, Gauge] = {}

    def set(self, name: str, labels: dict[str, str], value: float) -> None:
        gauge = self._gauges.get(name)
        if gauge is None:
            gauge = Gauge(f"drive_health_{name}", f"Drive health: {name}", list(labels), registry=self._registry)
            self._gauges[name] = gauge
        gauge.labels(**labels).set(value)


def render(
    host: str,
    drives: list[Drive],
    failures: list[ReadFailure],
    now: float,
    io_counters: list[IoCounters] | None = None,
    asleep: int = 0,
) -> CollectorRegistry:
    registry = CollectorRegistry()
    families = _Families(registry)
    families.set("last_run_timestamp_seconds", {"host": host}, now)
    families.set("asleep_drives", {"host": host}, asleep)
    for failure in failures:
        families.set("collect_success", {"host": host, "device": failure.device}, 0)
    counters = {c.block_device: c for c in io_counters or []}
    for drive in drives:
        labels = dict(zip(_LABELS, (host, drive.device, drive.block_device, drive.model, drive.serial), strict=True))
        # a document without the SMART verdict means the drive no longer answers health commands
        families.set("collect_success", {"host": host, "device": drive.device}, float("smart_passed" in drive.values))
        families.set("info", {**labels, "firmware": drive.firmware, "media": drive.media}, 1)
        for key, value in drive.values.items():
            families.set(key, labels, value)
        verdict = assess(drive)
        families.set("status", labels, int(verdict.status))
        for issue in verdict.issues:
            families.set("issue", {**labels, "issue": issue}, 1)
        if drive.self_test is not None:
            families.set("selftest_passed", labels, float(drive.self_test.passed))
            families.set("selftest_power_on_hours", labels, drive.self_test.power_on_hours)
        rating = drive.rating
        if rating is not None:
            for key, value in (
                ("rated_load_cycles", rating.load_cycles),
                ("rated_read_bytes_per_second", rating.read_bytes_per_second),
                ("rated_write_bytes_per_second", rating.write_bytes_per_second),
                ("rated_endurance_bytes", rating.endurance_bytes),
            ):
                if value is not None:
                    families.set(key, labels, value)
        io = counters.get(drive.block_device)
        if io is not None:
            families.set("io_reads_total", labels, io.reads)
            families.set("io_writes_total", labels, io.writes)
            families.set("io_read_seconds_total", labels, io.read_seconds)
            families.set("io_write_seconds_total", labels, io.write_seconds)
            families.set("io_read_bytes_total", labels, io.read_bytes)
            families.set("io_written_bytes_total", labels, io.write_bytes)
    return registry
