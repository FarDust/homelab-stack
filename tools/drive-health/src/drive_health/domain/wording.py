"""Every sentence a person reads about a drive, in one place.

The dashboard, the alerts and cluster-console show these strings only through metric labels
(`drive_health_verdict`, `drive_health_finding`, `drive_health_text_info`); none of them keeps its own copy.
Rules are generic: a sentence is filled with the drive's measured values and the limits the drive reports
itself, never written for one host, model or incident; as decided in docs/adr/drive_health_monitoring_adr.md.
"""

from __future__ import annotations

from drive_health.domain.models import Drive, Level

NO_DATA = "no data"
_KIND = {"hdd": "HDD", "ssd": "SSD", "nvme": "NVMe"}
_MAX_LOCATIONS = 3

# The state answers "how bad"; its action answers "buy it, watch it, or turn it off".
STATE = {
    Level.REPLACE_NOW: "Replace now",
    Level.REPLACE_SOON: "Replace soon",
    Level.WATCH: "Keep an eye on it",
    Level.OK: "Healthy",
    Level.UNKNOWN: "No data",
}
ACTION = {
    Level.REPLACE_NOW: "Copy what matters to another disk today, then stop using this one and buy a replacement.",
    Level.REPLACE_SOON: (
        "Still working; keep it on. Check that its data is backed up and buy a replacement in the next few weeks."
    ),
    Level.WATCH: "No need to buy anything or turn it off. Look again next week; act only if the number grows.",
    Level.OK: "Nothing to do.",
    Level.UNKNOWN: "Check that drive-health can read this disk (permissions, USB adapter or controller).",
}
# a finding whose cause is not the disk itself gets a more specific action
ACTION_CABLE = "Reseat or swap the SATA cable and port; the disk itself may be fine. No need to buy a disk yet."
ACTION_COOL = "Improve airflow around the disk. No need to buy anything or turn it off."
ACTION_WEAR_NEAR = "Still working; keep it on. Plan to buy a replacement before it reaches 100 %."

NORMAL_ZERO = "normal is 0"


def more(text: str, count: int) -> str:
    return text if count == 0 else f"{text} (and {count} more warning{'s' if count > 1 else ''})"


# --- findings: (what was measured; what normal is) -------------------------------------------------------------


def smart_failed() -> str:
    return "The disk reports itself as failing (SMART); normal is that it reports passed"


def self_test_failed() -> str:
    return "The disk failed its own last self-test; normal is that it passes"


def no_smart() -> str:
    return "The disk does not report its SMART health; normal is that it does"


def nvme_temperature_alarm() -> str:
    return "The disk raised its own temperature alarm; normal is no alarm"


NVME_WARNING_BITS = (
    (0x01, "spare blocks fell below the disk's own minimum"),
    (0x04, "internal errors degraded its reliability"),
    (0x08, "it switched itself to read-only"),
    (0x10, "its backup memory failed"),
)


def nvme_critical(reasons: str) -> str:
    return f"The disk raised a critical alarm: {reasons or 'an undocumented warning'}; normal is no alarm"


def spare_below(spare: float, floor: float) -> str:
    return f"Spare blocks at {number(spare)} %, below the disk's own minimum of {number(floor)} %"


def failing_attributes(count: float) -> str:
    return f"{number(count)} SMART indicators below the disk's own failure threshold; {NORMAL_ZERO}"


DEFECT_TEXT = {
    "pending_sectors": "{n} sectors that cannot be read and are waiting to be replaced",
    "offline_uncorrectable_sectors": "{n} unreadable sectors found by the disk's own scan",
    "reported_uncorrectable_errors": "{n} reads the disk could not recover",
    "media_errors": "{n} data errors the disk could not correct",
    "reallocated_sectors": "{n} bad sectors already swapped for spare ones",
    "spin_retries": "{n} motor start-ups that needed a retry",
}


def defect(key: str, count: float) -> str:
    return f"{DEFECT_TEXT[key].format(n=number(count))}; {NORMAL_ZERO}"


def cable_errors(count: float) -> str:
    return f"{number(count)} transfer errors on the cable; {NORMAL_ZERO}"


def life_used(percent: float, watch_from: int) -> str:
    if percent >= 100:
        rated = f"{number(percent)} % of its rated life"
        return f"Has written all the data its maker guarantees ({rated}); normal is under 100 %"
    return f"Has written {number(percent)} % of the data its maker guarantees; warned from {watch_from} %"


def too_hot(limit: int) -> str:
    # the limit, not the live value, keeps this label stable between runs
    return f"Temperature above {limit} °C; normal is up to {limit} °C for this kind of disk"


def healthy(has_defect_counters: bool, percent: float | None) -> str:
    parts = ["0 bad sectors or read errors"] if has_defect_counters else []
    if percent is not None:
        parts.append(f"{number(percent)} % of its rated life used")
    return "; ".join(parts) if parts else "The disk reports no errors"


# --- texts the consumers need when the producer itself cannot speak (published as drive_health_text_info) -----

STALE = "Last reading is more than 1 h old"
STALE_ACTION = "Check that drive-health is still running on this host."
VANISHED = "The disk stopped appearing; worst state in the last 7 days: {state}"
VANISHED_ACTION = "Check that the disk is still connected and that drive-health can read it."
UNREADABLE = "drive-health could not read this disk"
MISSING = "A disk seen in the last 7 days no longer appears on this host"
GROWING = "New bad sectors or read errors in the last 24 h; normal is that the count stays flat"
SLOW = "Each operation took over 3 times this disk's own 28-day median for 6 h"
SLOW_ACTION = (
    "Check the load on the host first; if the load is normal, look at the disk's SMART state. No need to buy yet."
)


def consumer_texts() -> list[tuple[dict[str, str], int]]:
    """Rows of `drive_health_text_info`: labels and the level they stand for."""
    rows: list[tuple[dict[str, str], int]] = []
    for level in Level:
        rows.append(
            (
                {
                    "key": "level",
                    "level": str(int(level)),
                    "state": STATE[level],
                    "reason": "",
                    "action": ACTION[level],
                },
                level,
            )
        )
        vanished_action = ACTION[level] if level >= Level.REPLACE_SOON else VANISHED_ACTION
        rows.append(
            (
                {
                    "key": "vanished",
                    "level": str(int(level)),
                    "state": STATE[level] if level >= Level.WATCH else STATE[Level.UNKNOWN],
                    "reason": VANISHED.format(state=STATE[level]),
                    "action": vanished_action,
                },
                level,
            )
        )
    unknown = STATE[Level.UNKNOWN]
    rows.append(({"key": "stale", "level": "-1", "state": unknown, "reason": STALE, "action": STALE_ACTION}, -1))
    rows.append(
        (
            {
                "key": "unreadable",
                "level": "-1",
                "state": unknown,
                "reason": UNREADABLE,
                "action": ACTION[Level.UNKNOWN],
            },
            -1,
        )
    )
    rows.append(({"key": "missing", "level": "-1", "state": unknown, "reason": MISSING, "action": VANISHED_ACTION}, -1))
    soon = STATE[Level.REPLACE_SOON]
    rows.append(
        ({"key": "growing", "level": "2", "state": soon, "reason": GROWING, "action": ACTION[Level.REPLACE_SOON]}, 2)
    )
    watch = STATE[Level.WATCH]
    rows.append(({"key": "slow", "level": "1", "state": watch, "reason": SLOW, "action": SLOW_ACTION}, 1))
    return rows


# --- numbers and identity -------------------------------------------------------------------------------------


def number(value: float) -> str:
    """Whole number with thousands separators: 2744 -> "2,744"."""
    return f"{int(value):,}"


def decimal(value: float) -> str:
    return f"{value:.1f}"


def kind(drive: Drive) -> str:
    return _KIND[drive.media]


def size(capacity_bytes: int | None) -> str:
    """Decimal units, as printed on the drive's label: 1000204886016 -> "1 TB", 120034123776 -> "120 GB"."""
    if capacity_bytes is None:
        return NO_DATA
    if capacity_bytes >= 1e12:
        return f"{decimal(capacity_bytes / 1e12).removesuffix('.0')} TB"
    return f"{round(capacity_bytes / 1e9)} GB"


def location(locations: tuple[str, ...] | None) -> str:
    if locations is None:
        return NO_DATA
    if not locations:
        return "not mounted"
    shown = " ".join(locations[:_MAX_LOCATIONS])
    hidden = len(locations) - _MAX_LOCATIONS
    return f"{shown} +{hidden}" if hidden > 0 else shown


def unlettered_volume(label: str) -> str:
    return f"{label} (no letter)"


def short_model(model: str) -> str:
    """Model without the vendor's revision suffix: "VENDOR ABC123-XYZ" -> "VENDOR ABC123"."""
    return model.split("-", 1)[0] if " " in model else model


def identity(host: str | None, drive: Drive) -> str:
    """How a person recognises the drive, from discovered values only: host, mounts, model, size and kind."""
    parts = (location(drive.locations), short_model(drive.model), size(drive.capacity_bytes), kind(drive))
    return " · ".join((host, *parts) if host else parts)
