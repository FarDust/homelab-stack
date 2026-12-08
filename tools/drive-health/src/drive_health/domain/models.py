"""Typed readings. `None` means the drive or the platform does not expose the value; it is never turned into 0."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import IntEnum


class DriveHealthError(Exception):
    """A drive or the drive list could not be read."""


class Level(IntEnum):
    """How bad a drive is; ordered so `max` gives the worst. Shown to people only as `STATE_TEXT`."""

    UNKNOWN = -1
    OK = 0
    WATCH = 1
    REPLACE_SOON = 2
    REPLACE_NOW = 3


STATE_TEXT = {
    Level.UNKNOWN: "Sin dato",
    Level.OK: "Bien",
    Level.WATCH: "Vigilar",
    Level.REPLACE_SOON: "Cambiar pronto",
    Level.REPLACE_NOW: "Cambiar ya",
}


@dataclass(frozen=True)
class Rating:
    """Manufacturer figures for one model, with the page they come from."""

    model_prefix: str
    source: str
    rotation_rpm: int | None = None
    load_cycles: int | None = None
    read_bytes_per_second: float | None = None
    write_bytes_per_second: float | None = None
    endurance_bytes: float | None = None


@dataclass(frozen=True)
class SelfTest:
    passed: bool
    power_on_hours: int


@dataclass(frozen=True)
class Drive:
    device: str
    block_device: str
    model: str
    serial: str
    firmware: str
    media: str  # hdd | ssd | nvme
    values: dict[str, float] = field(default_factory=dict)
    self_test: SelfTest | None = None
    rating: Rating | None = None
    capacity_bytes: int | None = None
    locations: tuple[str, ...] | None = None  # None: the platform could not say where the drive is mounted


@dataclass(frozen=True)
class Placement:
    """What the operating system says about a physical disk: where it is mounted and its size."""

    locations: tuple[str, ...]
    size_bytes: int | None = None


@dataclass(frozen=True)
class Finding:
    """One observation in plain Spanish: what is wrong with the number and what normal is, and what to do."""

    level: Level
    text: str
    action: str


@dataclass(frozen=True)
class Verdict:
    level: Level
    findings: tuple[Finding, ...]  # worst first
    reason: str
    action: str

    @property
    def state(self) -> str:
        return STATE_TEXT[self.level]


@dataclass(frozen=True)
class ReadFailure:
    device: str
    reason: str


@dataclass(frozen=True)
class IoCounters:
    block_device: str
    reads: int
    writes: int
    read_seconds: float
    write_seconds: float
    read_bytes: int
    write_bytes: int
