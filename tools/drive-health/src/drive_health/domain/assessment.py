"""One verdict per drive, so the dashboard, the console and the alerts agree."""

from __future__ import annotations

from drive_health.domain.models import Assessment, Drive, Status

ENDURANCE_WATCH_PERCENT = 90
TEMPERATURE_WATCH_CELSIUS = {"hdd": 50, "ssd": 70, "nvme": 70}
_COUNTERS = (
    ("pending_sectors", "pending sectors"),
    ("offline_uncorrectable_sectors", "offline uncorrectable"),
    ("reported_uncorrectable_errors", "reported uncorrectable"),
    ("media_errors", "media errors"),
    ("reallocated_sectors", "reallocated sectors"),
)


def assess(drive: Drive) -> Assessment:
    values = drive.values
    failures: list[str] = []
    watches: list[str] = []

    if values.get("smart_passed") == 0:
        failures.append("SMART self-assessment FAILED")
    if values.get("critical_warning", 0):
        failures.append("NVMe critical warning")
    spare = values.get("available_spare_percent")
    threshold = values.get("available_spare_threshold_percent")
    if spare is not None and threshold is not None and spare < threshold:
        failures.append("spare below threshold")
    if values.get("failing_attributes", 0):
        failures.append("attribute below its threshold")
    if drive.self_test is not None and not drive.self_test.passed:
        failures.append("self-test failed")

    for key, label in _COUNTERS:
        count = values.get(key, 0)
        if count > 0:
            watches.append(f"{int(count)} {label}")
    used = values.get("endurance_used_percent")
    if used is not None and used >= ENDURANCE_WATCH_PERCENT:
        watches.append(f"{int(used)}% endurance used")
    rated = drive.rating.load_cycles if drive.rating else None
    cycles = values.get("load_cycles")
    if rated and cycles is not None and cycles > rated:
        watches.append(f"load cycles {cycles / rated:.1f}x rating")
    temperature = values.get("temperature_celsius")
    if temperature is not None and temperature > TEMPERATURE_WATCH_CELSIUS[drive.media]:
        watches.append(f"{int(temperature)} C")
    if "smart_passed" not in values:
        watches.append("SMART status unavailable")

    status = Status.FAIL if failures else Status.WATCH if watches else Status.OK
    return Assessment(status, tuple(failures + watches))
