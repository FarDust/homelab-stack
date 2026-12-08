"""Typed readings. `None` means the drive or the platform does not expose the value; it is never turned into 0."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import IntEnum


class DriveHealthError(Exception):
    """A drive or the drive list could not be read."""


class Status(IntEnum):
    OK = 0
    WATCH = 1
    FAIL = 2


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


@dataclass(frozen=True)
class Assessment:
    status: Status
    issues: tuple[str, ...]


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
