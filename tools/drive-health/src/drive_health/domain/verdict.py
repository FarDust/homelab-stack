"""One verdict per drive from generic rules, so the dashboard, the console and the alerts say the same thing.

Thresholds and their sources: docs/adr/drive_health_monitoring_adr.md, section "Plain-language verdicts".
Every limit is either a generic rule for the kind of disk or a value the drive reports about itself.
"""

from __future__ import annotations

from drive_health.domain import wording as w
from drive_health.domain.models import Drive, Finding, Level, Verdict

ENDURANCE_WATCH_PERCENT = 90
ENDURANCE_REPLACE_PERCENT = 100
TEMPERATURE_LIMIT_CELSIUS = {"hdd": 50, "ssd": 70, "nvme": 70}

# NVMe critical warning bits (NVM Express base specification, SMART / Health Information log, byte 0).
# Temperature (bit 1) is transient and gets the same level as a hot SATA drive; the rest mean the drive is failing.
_NVME_TEMPERATURE_BIT = 0x02


def _declared_failures(drive: Drive) -> list[Finding]:
    """The drive itself reports failure, against its own thresholds."""
    values = drive.values
    now = w.ACTION[Level.REPLACE_NOW]
    found: list[Finding] = []
    if values.get("smart_passed") == 0:
        found.append(Finding(Level.REPLACE_NOW, w.smart_failed(), now))
    warning = int(values.get("critical_warning", 0))
    if warning & _NVME_TEMPERATURE_BIT:
        found.append(Finding(Level.WATCH, w.nvme_temperature_alarm(), w.ACTION_COOL))
    failing_bits = warning & ~_NVME_TEMPERATURE_BIT
    if failing_bits:
        reasons = ", ".join(text for bit, text in w.NVME_WARNING_BITS if failing_bits & bit)
        found.append(Finding(Level.REPLACE_NOW, w.nvme_critical(reasons), now))
    spare = values.get("available_spare_percent")
    floor = values.get("available_spare_threshold_percent")
    if spare is not None and floor is not None and spare < floor:
        found.append(Finding(Level.REPLACE_NOW, w.spare_below(spare, floor), now))
    failing = values.get("failing_attributes", 0)
    if failing:
        found.append(Finding(Level.REPLACE_NOW, w.failing_attributes(failing), now))
    if drive.self_test is not None and not drive.self_test.passed:
        found.append(Finding(Level.REPLACE_NOW, w.self_test_failed(), now))
    return found


def _defects(drive: Drive) -> list[Finding]:
    """Unreadable data. On a spinning disk a sector it cannot read is the failure itself; an SSD remaps more."""
    values = drive.values
    unreadable = Level.REPLACE_NOW if drive.media == "hdd" else Level.REPLACE_SOON
    found: list[Finding] = []
    for key, level in (
        ("pending_sectors", unreadable),
        ("offline_uncorrectable_sectors", unreadable),
        ("reported_uncorrectable_errors", Level.REPLACE_SOON),
        ("media_errors", Level.REPLACE_SOON),
        ("reallocated_sectors", Level.WATCH),
        ("spin_retries", Level.WATCH),
    ):
        count = values.get(key, 0)
        if count > 0:
            found.append(Finding(level, w.defect(key, count), w.ACTION[level]))
    crc = values.get("crc_errors", 0)
    if crc > 0:
        found.append(Finding(Level.WATCH, w.cable_errors(crc), w.ACTION_CABLE))
    return found


def _wear(drive: Drive) -> list[Finding]:
    values = drive.values
    found: list[Finding] = []
    used = values.get("endurance_used_percent")
    if used is not None and used >= ENDURANCE_REPLACE_PERCENT:
        found.append(
            Finding(Level.REPLACE_SOON, w.life_used(used, ENDURANCE_WATCH_PERCENT), w.ACTION[Level.REPLACE_SOON])
        )
    elif used is not None and used >= ENDURANCE_WATCH_PERCENT:
        found.append(Finding(Level.WATCH, w.life_used(used, ENDURANCE_WATCH_PERCENT), w.ACTION_WEAR_NEAR))
    temperature = values.get("temperature_celsius")
    limit = TEMPERATURE_LIMIT_CELSIUS[drive.media]
    if temperature is not None and temperature > limit:
        found.append(Finding(Level.WATCH, w.too_hot(limit), w.ACTION_COOL))
    return found


def judge(drive: Drive) -> Verdict:
    findings = _declared_failures(drive) + _defects(drive) + _wear(drive)
    if "smart_passed" not in drive.values:
        findings.append(Finding(Level.UNKNOWN, w.no_smart(), w.ACTION[Level.UNKNOWN]))
    ordered = tuple(sorted(findings, key=lambda f: f.level, reverse=True))  # stable: rule order within a level
    if not ordered:
        counters = any(key in drive.values for key in ("reallocated_sectors", "pending_sectors", "media_errors"))
        reason = w.healthy(counters, drive.values.get("endurance_used_percent"))
        return Verdict(Level.OK, (), reason, w.ACTION[Level.OK])
    worst = ordered[0]
    return Verdict(worst.level, ordered, w.more(worst.text, len(ordered) - 1), worst.action)


def legacy_status(level: Level) -> int:
    """`drive_health_status` of 0.1: 0 ok, 1 watch, 2 fail. Deprecated; removed in a later minor release."""
    if level is Level.REPLACE_NOW:
        return 2
    return 0 if level is Level.OK else 1
