"""Ports the use case depends on; concrete adapters live in pterodactyl_backup_retention.adapters."""

from __future__ import annotations

from datetime import datetime
from typing import Protocol

from pterodactyl_backup_retention.domain import Backup, StoredObject


class PanelPort(Protocol):
    def list_backups(self) -> list[Backup]: ...

    def delete_backup(self, uuid: str) -> None: ...


class ObjectStorePort(Protocol):
    def list_source(self) -> list[StoredObject]:
        """Every readable version of the backup objects the Panel wrote, deleted versions included."""

    def list_archive(self) -> list[StoredObject]:
        """The live archive copies."""

    def archive(self, item: StoredObject) -> StoredObject:
        """Copy exactly this version into the archive prefix and return the copy as stored."""


class MetricsPort(Protocol):
    def publish(
        self,
        *,
        success: bool,
        newest_completed: datetime | None,
        remote: int,
        local: int,
        archived: int,
        unarchived: int | None,
    ) -> None: ...
