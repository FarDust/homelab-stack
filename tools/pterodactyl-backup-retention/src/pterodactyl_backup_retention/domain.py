"""Pure rules: which objects still need an archive copy, which Panel records may go, and whether the newest is fresh."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta


class RetentionError(RuntimeError):
    """A retention invariant failed; nothing further is deleted."""


@dataclass(frozen=True, slots=True)
class Backup:
    uuid: str
    size_bytes: int
    created_at: datetime
    completed_at: datetime | None
    is_successful: bool
    is_locked: bool
    remote: bool = False  # True when the GCS object exists with the recorded size

    @property
    def complete(self) -> bool:
        return self.is_successful and self.completed_at is not None


@dataclass(frozen=True, slots=True)
class StoredObject:
    """One version of a backup object; `live` is False for a version the Panel already deleted."""

    uuid: str
    size_bytes: int
    crc32c: str
    created_at: datetime
    generation: str
    live: bool = True

    def same_content(self, other: StoredObject) -> bool:
        return (self.size_bytes, self.crc32c) == (other.size_bytes, other.crc32c)


def live_objects(stored: list[StoredObject]) -> dict[str, StoredObject]:
    return {o.uuid: o for o in stored if o.live}


@dataclass(frozen=True, slots=True)
class ArchiveGap:
    missing: tuple[StoredObject, ...]
    conflicting: tuple[StoredObject, ...]


def archive_gap(source: list[StoredObject], archive: dict[str, StoredObject]) -> ArchiveGap:
    """Backups without an archive copy, and those whose copy has other content; oldest first.

    Versions the Panel already deleted count too: they expire, so this is the last chance to keep them.
    The live version of a backup wins over a deleted one, then the most recent.
    """
    best: dict[str, StoredObject] = {}
    for item in sorted(source, key=lambda o: (o.live, o.created_at)):
        best[item.uuid] = item
    items = sorted(best.values(), key=lambda o: o.created_at)
    return ArchiveGap(
        missing=tuple(o for o in items if o.uuid not in archive),
        conflicting=tuple(o for o in items if o.uuid in archive and not archive[o.uuid].same_content(o)),
    )


@dataclass(frozen=True, slots=True)
class Plan:
    newest: Backup
    newest_age: timedelta
    stale: bool
    delete: tuple[Backup, ...]
    local_count: int


def plan(backups: list[Backup], *, keep: int, max_age: timedelta, now: datetime) -> Plan:
    """Keep the newest `keep` complete remote backups; older unlocked remote ones may be deleted.

    Backups without a matching GCS object (local Wings backups) are never selected;
    the Panel cannot archive them, so they are only counted.
    """
    if keep < 1:
        raise RetentionError("keep must be at least 1")
    remote = sorted((b for b in backups if b.complete and b.remote), key=lambda b: b.created_at, reverse=True)
    if not remote:
        raise RetentionError("no complete remote backup exists")
    newest = remote[0]
    assert newest.completed_at is not None  # complete implies completed_at
    age = now - newest.completed_at
    victims = tuple(b for b in remote[keep:] if not b.is_locked)
    local = sum(1 for b in backups if b.complete and not b.remote)
    return Plan(newest, age, age > max_age, victims, local)
