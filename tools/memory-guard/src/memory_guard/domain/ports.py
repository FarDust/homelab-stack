"""Ports the use case depends on."""

from __future__ import annotations

from datetime import datetime
from typing import Protocol

from memory_guard.domain.models import (
    Attribution,
    GuardState,
    LoadedModel,
    MemorySample,
    PoolDiagnostics,
    ProcessTreeUsage,
    ProcessUsage,
    ReclaimRecord,
)
from memory_guard.domain.volumes import VolumeScan


class MemoryProbe(Protocol):
    def sample(self) -> MemorySample: ...


class ProcessLister(Protocol):
    def top_by_private_bytes(self, limit: int) -> tuple[list[ProcessUsage], int]:
        """Return the top processes and how many could not be read."""
        ...


class ProcessTreeProbe(Protocol):
    def usage(self) -> ProcessTreeUsage | None:
        """Descendants of every root process, or None when no root is running. Raise ProbeError when unreadable."""
        ...


class AlertSink(Protocol):
    def send(self, text: str) -> None:
        """Raise AlertError unless delivery is confirmed."""
        ...


class StateStore(Protocol):
    def load(self) -> GuardState: ...
    def save(self, state: GuardState) -> None: ...


class Clock(Protocol):
    def now(self) -> datetime: ...


class WslControl(Protocol):
    def is_running(self) -> bool:
        """True only when the distro is already running; never starts it. Raise ReclaimError if unknown."""
        ...

    def drop_cache(self) -> None:
        """Drop the guest page cache. Raise ReclaimError on failure or timeout."""
        ...


class VmmemProbe(Protocol):
    def private_bytes(self) -> int:
        """Private bytes of the WSL VM process. Raise ProbeError when the counter is missing."""
        ...


class ReclaimLog(Protocol):
    def recent(self, since: datetime) -> list[ReclaimRecord]: ...
    def append(self, record: ReclaimRecord) -> None: ...


class Reclaimer(Protocol):
    def __call__(self, sample: MemorySample, consecutive_low: int) -> ReclaimRecord | None:
        """Return the record of a drop that ran, None when a guard declined; raise GuardError on failure."""
        ...

    def eligible(self, consecutive_low: int) -> bool:
        """True when the policy guards (enabled, sustained samples, interval, hourly cap) would allow a drop now."""
        ...

    def last_summary(self) -> str | None: ...


class GpuMemoryProbe(Protocol):
    def dedicated_usage(self) -> int:
        """Host GPU dedicated memory in use, summed over adapters. Raise ProbeError when the counter is unavailable."""
        ...


class ModelResidencyProbe(Protocol):
    def loaded_models(self) -> list[LoadedModel]:
        """Models Ollama holds in memory. Raise ProbeError when the endpoint is unset, down or answers badly."""
        ...


class CauseAttributor(Protocol):
    def __call__(self) -> Attribution:
        """Name why headroom is low. Never raises: an unreadable signal becomes an explicit 'cause unknown'."""
        ...


class DistroStatus(Protocol):
    def is_running(self) -> bool:
        """True only when the distro is already running; never starts it. Raise a GuardError if unknown."""
        ...


class TextfileWriter(Protocol):
    def write(self, content: str) -> None:
        """Atomically replace the guest textfile with `content`. Raise PublishError on failure or timeout."""
        ...


class VolumeProbe(Protocol):
    def scan(self) -> VolumeScan:
        """Free and total bytes of every fixed volume; an unreadable volume is listed, not dropped."""
        ...


class PoolDiagnosticsProbe(Protocol):
    def __call__(self) -> PoolDiagnostics:
        """Page reads per second and `File` pool tag count. Never raises: an unreadable value is `Unknown(reason)`."""
        ...
