"""Turn one `smartctl --json -x` document into a `Drive`."""

from __future__ import annotations

import re
from typing import Any

from drive_health.domain.models import Drive, DriveHealthError, SelfTest

# ATA attribute id -> metric key, read from the formatted raw value (packed raw integers are vendor encodings).
_ATA_RAW = {
    4: "start_stop_count",
    5: "reallocated_sectors",
    10: "spin_retries",
    11: "calibration_retries",
    187: "reported_uncorrectable_errors",
    188: "command_timeouts",
    193: "load_cycles",
    197: "pending_sectors",
    198: "offline_uncorrectable_sectors",
    199: "crc_errors",
}
_ATA_NORMALIZED = {3: "spin_up_time_normalized", 7: "seek_error_rate_normalized"}
_DEVICE_STATISTICS = {
    "Percentage Used Endurance Indicator": "endurance_used_percent",
    "Number of Reported Uncorrectable Errors": "reported_uncorrectable_errors",
}
_NVME = {
    "critical_warning": "critical_warning",
    "available_spare": "available_spare_percent",
    "available_spare_threshold": "available_spare_threshold_percent",
    "percentage_used": "endurance_used_percent",
    "media_errors": "media_errors",
    "num_err_log_entries": "error_log_entries",
    "unsafe_shutdowns": "unsafe_shutdowns",
}
_SPIN_UP_MIN_MS = 100  # smaller raw values are vendor codes, not milliseconds
_NVME_DATA_UNIT = 512_000
_NVME_FAILED_RESULTS = {5, 6, 7}


def _leading_int(text: str) -> int | None:
    match = re.match(r"\s*(\d+)", text)
    return int(match.group(1)) if match else None


def block_device_name(device: str, windows: bool, nvme_namespaces: dict[str, str]) -> str:
    """Name under which the operating system counts I/O for a smartctl device (`/dev/sda`, `/dev/nvme0`)."""
    short = device.rsplit("/", 1)[-1]
    if windows:
        match = re.fullmatch(r"sd([a-z])", short)
        if match:  # smartctl on Windows names \\.\PhysicalDriveN as sd<letter N>
            return f"PhysicalDrive{ord(match.group(1)) - ord('a')}"
        return short
    return nvme_namespaces.get(short, short)


def parse(document: dict[str, Any], *, windows: bool = False, nvme_namespaces: dict[str, str] | None = None) -> Drive:
    try:
        device = document["device"]["name"]
        protocol = document["device"]["type"]
        model = document["model_name"]
        serial = document["serial_number"]
    except KeyError as exc:
        raise DriveHealthError(f"smartctl output lacks the required field {exc.args[0]!r}") from exc

    values: dict[str, float] = {}
    nvme = protocol == "nvme"
    rotation = document.get("rotation_rate")
    media = "nvme" if nvme else ("hdd" if rotation else "ssd")
    if rotation is not None:
        values["nominal_rotation_rpm"] = rotation

    status = document.get("smart_status")
    if status is not None:
        values["smart_passed"] = float(bool(status["passed"]))
    if "temperature" in document and "current" in document["temperature"]:
        values["temperature_celsius"] = document["temperature"]["current"]
    if "power_on_time" in document:
        values["power_on_hours"] = document["power_on_time"]["hours"]
    if "power_cycle_count" in document:
        values["power_cycles"] = document["power_cycle_count"]

    for page in (document.get("ata_device_statistics") or {}).get("pages", []):
        for entry in (page or {}).get("table") or []:
            key = _DEVICE_STATISTICS.get(entry.get("name"))
            if key and "value" in entry:
                values[key] = entry["value"]

    failing = 0
    attributes = (document.get("ata_smart_attributes") or {}).get("table", [])
    for attribute in attributes:
        number = attribute["id"]
        raw = _leading_int(attribute["raw"]["string"])
        if number in _ATA_RAW and raw is not None:
            values[_ATA_RAW[number]] = raw
        if number in _ATA_NORMALIZED:
            values[_ATA_NORMALIZED[number]] = attribute["value"]
        if number == 3 and raw is not None and raw >= _SPIN_UP_MIN_MS:
            values["spin_up_time_ms"] = raw
        if number == 9 and "power_on_hours" not in values and raw is not None:
            values["power_on_hours"] = raw
        if attribute["name"] == "Host_Writes_GiB" and raw is not None:
            values["written_bytes"] = raw * 2**30
        if attribute.get("when_failed") == "now":
            failing += 1
    if attributes:
        values["failing_attributes"] = failing
        if any(attribute["id"] == 3 and attribute["value"] > 0 for attribute in attributes) and rotation is None:
            media = "hdd"  # only a spinning drive reports Spin_Up_Time; Windows hides the rotation rate

    errors = document.get("ata_smart_error_log") or {}
    for log in ("extended", "summary"):
        if log in errors and "count" in errors[log]:
            values["error_log_entries"] = errors[log]["count"]
            break

    health = document.get("nvme_smart_health_information_log")
    if health is not None:
        for source, key in _NVME.items():
            if source in health:
                values[key] = health[source]
        if "data_units_written" in health:
            values["written_bytes"] = health["data_units_written"] * _NVME_DATA_UNIT
    if not nvme and media == "ssd":
        endurance = document.get("endurance_used")
        if endurance is not None and "current_percent" in endurance:
            values["endurance_used_percent"] = endurance["current_percent"]

    return Drive(
        device=device.rsplit("/", 1)[-1],
        block_device=block_device_name(device, windows, nvme_namespaces or {}),
        model=model,
        serial=serial,
        firmware=document.get("firmware_version", "unknown"),
        media=media,
        values=values,
        self_test=_self_test(document),
        capacity_bytes=_capacity(document),
    )


def _capacity(document: dict[str, Any]) -> int | None:
    """Size in bytes; optional because some USB bridges hide it."""
    capacity = document.get("user_capacity") or {}
    if "bytes" in capacity:
        return int(capacity["bytes"])
    if "nvme_total_capacity" in document:
        return int(document["nvme_total_capacity"])
    return None


def _self_test(document: dict[str, Any]) -> SelfTest | None:
    """Most recent completed self-test; aborted or running entries say nothing about the drive."""
    ata = document.get("ata_smart_self_test_log") or {}
    for log in ("extended", "standard"):
        for entry in (ata.get(log) or {}).get("table", []):
            if "passed" in entry["status"]:
                return SelfTest(bool(entry["status"]["passed"]), entry["lifetime_hours"])
    for entry in (document.get("nvme_self_test_log") or {}).get("table", []):
        result = entry["self_test_result"]["value"]
        if result == 0 or result in _NVME_FAILED_RESULTS:
            return SelfTest(result == 0, entry["power_on_hours"])
    return None
