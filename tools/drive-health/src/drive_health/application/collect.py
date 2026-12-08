"""Collect every drive once and publish the result; one unreadable drive does not hide the others."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any, Protocol

from prometheus_client import CollectorRegistry

from drive_health.domain import metrics, smartctl
from drive_health.domain.models import Drive, DriveHealthError, IoCounters, Placement, Rating, ReadFailure
from drive_health.domain.ratings import rate


class SmartSource(Protocol):
    def scan(self) -> list[tuple[str, str]]:
        """(device, smartctl type) of every drive. Raise DriveHealthError when the list cannot be read."""

    def read(self, device: str, device_type: str) -> dict[str, Any] | None:
        """JSON document of one drive, or None when it sleeps in standby."""


class Publisher(Protocol):
    def publish(self, registry: CollectorRegistry) -> None: ...


@dataclass(frozen=True)
class Collection:
    drives: list[Drive]
    failures: list[ReadFailure]
    asleep: list[str]
    location_error: str | None = None  # why drives carry no location; None when they were located


@dataclass
class Collector:
    source: SmartSource
    ratings: tuple[Rating, ...]
    clock: Callable[[], float]
    windows: bool
    nvme_namespaces: dict[str, str]
    exclude: frozenset[str] = frozenset()
    io_counters: Callable[[], list[IoCounters]] | None = None
    locate: Callable[[], dict[str, Placement]] | None = None

    def collect(self) -> Collection:
        drives: list[Drive] = []
        failures: list[ReadFailure] = []
        asleep: list[str] = []
        devices = [d for d in self.source.scan() if d[0].rsplit("/", 1)[-1] not in self.exclude]
        if not devices:
            raise DriveHealthError("smartctl reports no drives; run it with the rights needed to open them")
        for device, device_type in devices:
            short = device.rsplit("/", 1)[-1]
            try:
                document = self.source.read(device, device_type)
                if document is None:
                    asleep.append(short)
                    continue
                drive = smartctl.parse(document, windows=self.windows, nvme_namespaces=self.nvme_namespaces)
                drives.append(rate(drive, self.ratings))
            except (DriveHealthError, KeyError, TypeError, ValueError) as exc:
                failures.append(ReadFailure(short, f"{type(exc).__name__}: {exc}"))
        if self.locate is None:
            return Collection(drives, failures, asleep)
        try:
            places = self.locate()
        except DriveHealthError as exc:
            return Collection(drives, failures, asleep, f"locations: {exc}")
        located = [_placed(d, places.get(d.block_device)) for d in drives]
        return Collection(located, failures, asleep)

    def publish(self, host: str, publisher: Publisher) -> Collection:
        collection = self.collect()
        counters = self.io_counters() if self.io_counters else None
        publisher.publish(
            metrics.render(
                host,
                collection.drives,
                collection.failures,
                self.clock(),
                counters,
                len(collection.asleep),
                located=None if self.locate is None else collection.location_error is None,
            )
        )
        return collection


def _placed(drive: Drive, placement: Placement | None) -> Drive:
    if placement is None:
        return replace(drive, locations=())  # the platform answered and this disk has no mounted volume
    capacity = drive.capacity_bytes if drive.capacity_bytes is not None else placement.size_bytes
    return replace(drive, locations=placement.locations, capacity_bytes=capacity)
