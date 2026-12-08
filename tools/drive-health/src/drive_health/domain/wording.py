"""Spanish wording shared by every consumer: numbers, sizes, drive kind and the one-line drive identity."""

from __future__ import annotations

from drive_health.domain.models import Drive

NO_DATA = "sin dato"
_KIND = {"hdd": "HDD", "ssd": "SSD", "nvme": "NVMe"}
_MAX_LOCATIONS = 3


def number(value: float) -> str:
    """Whole number with Spanish thousands separators: 2744 -> "2.744"."""
    return f"{int(value):,}".replace(",", ".")


def decimal(value: float) -> str:
    """One decimal with a Spanish comma: 2.14 -> "2,1"."""
    return f"{value:.1f}".replace(".", ",")


def kind(drive: Drive) -> str:
    return _KIND[drive.media]


def size(capacity_bytes: int | None) -> str:
    """Decimal units, as printed on the drive's label: 1000204886016 -> "1 TB", 120034123776 -> "120 GB"."""
    if capacity_bytes is None:
        return NO_DATA
    if capacity_bytes >= 1e12:
        text = decimal(capacity_bytes / 1e12).removesuffix(",0")
        return f"{text} TB"
    return f"{round(capacity_bytes / 1e9)} GB"


def location(locations: tuple[str, ...] | None) -> str:
    if locations is None:
        return NO_DATA
    if not locations:
        return "sin montar"
    shown = " ".join(locations[:_MAX_LOCATIONS])
    hidden = len(locations) - _MAX_LOCATIONS
    return f"{shown} +{hidden}" if hidden > 0 else shown


def short_model(model: str) -> str:
    """Model without the vendor's revision suffix: "WDC WD10EZEX-60WN4A0" -> "WDC WD10EZEX"."""
    return model.split("-", 1)[0] if " " in model else model


def identity(host: str | None, drive: Drive) -> str:
    """How a person recognises the drive: host (when given), where it is mounted, model, size and kind."""
    parts = (location(drive.locations), short_model(drive.model), size(drive.capacity_bytes), kind(drive))
    return " · ".join((host, *parts) if host else parts)
