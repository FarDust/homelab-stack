"""Fixed-volume free space as a node-exporter textfile (docs/adr/memory_guard_adr.md, addendum 2026-12-02, 0.6.0).

Each volume carries a role label from configuration so the alert rule can tell work volumes (alert when nearly full)
from volumes that are meant to run full (role `full-ok`, for example a game library).
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum

from memory_guard.domain.errors import ProbeError
from memory_guard.domain.headroom import HOST_LABEL_PATTERN, TEXTFILE_DIR

VOLUMES_TEXTFILE_NAME = "memory_guard_volumes.prom"
VOLUMES_TEXTFILE_PATH = f"{TEXTFILE_DIR}/{VOLUMES_TEXTFILE_NAME}"
FREE_METRIC = "memory_guard_volume_free_bytes"
SIZE_METRIC = "memory_guard_volume_size_bytes"
READABLE_METRIC = "memory_guard_volume_readable"
TIMESTAMP_METRIC = "memory_guard_volume_sample_timestamp_seconds"
MISSING_METRIC = "memory_guard_volume_configured_missing"
# Role of a volume that has no configured role: explicit, still alerted (only `full-ok` is skipped).
UNASSIGNED_ROLE = "unassigned"
VOLUME_PATTERN = re.compile(r"^[A-Z]:$")
ROLE_PATTERN = re.compile(r"^[a-z][a-z0-9-]*$")


def _check_volume(volume: str) -> None:
    if not VOLUME_PATTERN.fullmatch(volume):
        raise ProbeError(f"volume {volume!r} must be a drive letter with a colon, like 'E:'")


def _check_bytes(name: str, value: object) -> None:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ProbeError(f"{name} must be an integer byte count, got {type(value).__name__}")
    if value < 0:
        raise ProbeError(f"{name} is negative ({value} bytes)")


@dataclass(frozen=True)
class VolumeReading:
    """Free and total bytes of one fixed volume, as the caller sees them (GetDiskFreeSpaceEx)."""

    volume: str
    free_bytes: int
    size_bytes: int

    def __post_init__(self) -> None:
        _check_volume(self.volume)
        _check_bytes(f"free bytes of {self.volume}", self.free_bytes)
        _check_bytes(f"size of {self.volume}", self.size_bytes)
        if self.size_bytes == 0 or self.free_bytes > self.size_bytes:
            raise ProbeError(
                f"volume {self.volume} reports {self.free_bytes} free of {self.size_bytes} bytes; the reading is "
                "inconsistent"
            )


@dataclass(frozen=True)
class UnreadableVolume:
    """A fixed volume whose free space could not be read (locked, removed, access denied)."""

    volume: str
    reason: str

    def __post_init__(self) -> None:
        _check_volume(self.volume)


@dataclass(frozen=True)
class VolumeScan:
    readings: tuple[VolumeReading, ...]
    unreadable: tuple[UnreadableVolume, ...]

    def __post_init__(self) -> None:
        if not self.readings and not self.unreadable:
            raise ProbeError("no fixed volume was found; the volume probe returned nothing")
        seen = [r.volume for r in self.readings] + [u.volume for u in self.unreadable]
        if len(seen) != len(set(seen)):
            raise ProbeError(f"volume probe returned a volume twice: {sorted(seen)}")


def parse_roles(spec: str) -> dict[str, str]:
    """Parse `E:=work|D:=full-ok` into {'E:': 'work', 'D:': 'full-ok'}. Empty text means no explicit roles."""
    roles: dict[str, str] = {}
    for part in (p.strip() for p in spec.split("|")):
        if not part:
            continue
        volume, sep, role = part.partition("=")
        volume, role = volume.strip().upper(), role.strip()
        if not sep or not VOLUME_PATTERN.fullmatch(volume) or not ROLE_PATTERN.fullmatch(role):
            raise ValueError(f"volume role {part!r} must look like 'E:=work' (role: lowercase letters, digits, '-')")
        if volume in roles:
            raise ValueError(f"volume {volume} has two roles")
        roles[volume] = role
    return roles


def render_volumes_textfile(
    scan: VolumeScan,
    roles: Mapping[str, str],
    default_role: str,
    host_label: str,
    sampled_at_unix: float,
) -> str:
    if not HOST_LABEL_PATTERN.fullmatch(host_label):
        raise ValueError(f"host label {host_label!r} must match {HOST_LABEL_PATTERN.pattern}")
    if not ROLE_PATTERN.fullmatch(default_role):
        raise ValueError(f"default role {default_role!r} must match {ROLE_PATTERN.pattern}")
    if not math.isfinite(sampled_at_unix) or sampled_at_unix <= 0:
        raise ProbeError(f"sample timestamp must be a positive finite unix time, got {sampled_at_unix!r}")

    def labels(volume: str) -> str:
        return f'{{host="{host_label}",volume="{volume}",role="{roles.get(volume, default_role)}"}}'

    readings: Sequence[VolumeReading] = sorted(scan.readings, key=lambda r: r.volume)
    unreadable: Sequence[UnreadableVolume] = sorted(scan.unreadable, key=lambda u: u.volume)
    lines = [
        f"# HELP {FREE_METRIC} Free bytes of a fixed Windows volume available to the memory-guard user.",
        f"# TYPE {FREE_METRIC} gauge",
        *(f"{FREE_METRIC}{labels(r.volume)} {r.free_bytes}" for r in readings),
        f"# HELP {SIZE_METRIC} Total bytes of a fixed Windows volume.",
        f"# TYPE {SIZE_METRIC} gauge",
        *(f"{SIZE_METRIC}{labels(r.volume)} {r.size_bytes}" for r in readings),
        f"# HELP {READABLE_METRIC} 1 when the volume's free space was read, 0 when the read failed.",
        f"# TYPE {READABLE_METRIC} gauge",
        *sorted(
            [f"{READABLE_METRIC}{labels(r.volume)} 1" for r in readings]
            + [f"{READABLE_METRIC}{labels(u.volume)} 0" for u in unreadable]
        ),
        f"# HELP {MISSING_METRIC} 1 for a volume that has a configured role but was not found among the fixed volumes.",
        f"# TYPE {MISSING_METRIC} gauge",
        *(
            f'{MISSING_METRIC}{{host="{host_label}",volume="{v}",role="{roles[v]}"}} 1'
            for v in sorted(set(roles) - {r.volume for r in readings} - {u.volume for u in unreadable})
        ),
        f"# HELP {TIMESTAMP_METRIC} Unix time when memory-guard sampled the volumes.",
        f"# TYPE {TIMESTAMP_METRIC} gauge",
        f'{TIMESTAMP_METRIC}{{host="{host_label}"}} {sampled_at_unix:.3f}',
    ]
    return "\n".join(lines) + "\n"


class VolumesStatus(StrEnum):
    DISABLED = "disabled"
    DISTRO_NOT_RUNNING = "distro_not_running"
    PUBLISHED = "published"


@dataclass(frozen=True)
class VolumesOutcome:
    status: VolumesStatus
    scan: VolumeScan | None = None
