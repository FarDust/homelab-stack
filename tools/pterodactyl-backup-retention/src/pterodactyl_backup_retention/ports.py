"""Ports the use case depends on; concrete adapters live in pterodactyl_backup_retention.adapters."""

from __future__ import annotations

from typing import Protocol

from pterodactyl_backup_retention.domain import Backup


class PanelPort(Protocol):
    def list_backups(self) -> list[Backup]: ...

    def delete_backup(self, uuid: str) -> None: ...


class ObjectStorePort(Protocol):
    def size_of_backup(self, uuid: str) -> int | None:
        """Size of the live object for the backup, or None when it does not exist."""

    def archive_backup(self, uuid: str) -> int:
        """Copy the object into the archive prefix and return the archived object's size."""


class MetricsPort(Protocol):
    def publish(
        self, *, success: bool, newest_completed_timestamp: float | None, remote: int, local: int, archived: int
    ) -> None: ...
