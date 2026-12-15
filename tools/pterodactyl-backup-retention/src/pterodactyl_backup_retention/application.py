"""Retention use case: verify the newest GCS copy, archive older ones, then delete them from the Panel."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta

from pterodactyl_backup_retention.domain import Backup, Plan, RetentionError, plan
from pterodactyl_backup_retention.ports import MetricsPort, ObjectStorePort, PanelPort


@dataclass(frozen=True, slots=True)
class Result:
    plan: Plan
    archived: tuple[str, ...]
    deleted: tuple[str, ...]
    remote: int


class RetentionService:
    def __init__(
        self,
        panel: PanelPort,
        store: ObjectStorePort,
        metrics: MetricsPort,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._panel = panel
        self._store = store
        self._metrics = metrics
        self._clock = clock

    def run(self, *, keep: int, max_age: timedelta, execute: bool) -> Result:
        archived: list[str] = []
        deleted: list[str] = []
        current: Plan | None = None
        backups: list[Backup] = []
        try:
            backups = [self._classify(b) for b in self._panel.list_backups()]
            current = plan(backups, keep=keep, max_age=max_age, now=self._clock())
            if current.stale:
                raise RetentionError(f"newest backup {current.newest.uuid} is older than {max_age}")
            if execute:
                for victim in current.archive_then_delete:
                    archived_size = self._store.archive_backup(victim.uuid)
                    if archived_size != victim.size_bytes:
                        raise RetentionError(f"archive size mismatch for {victim.uuid}; panel record kept")
                    archived.append(victim.uuid)
                    self._panel.delete_backup(victim.uuid)
                    deleted.append(victim.uuid)
        except Exception:
            self._publish(False, current, backups, len(archived))
            raise
        self._publish(True, current, backups, len(archived), removed=len(deleted))
        return Result(current, tuple(archived), tuple(deleted), self._remote_after(backups, deleted))

    def _classify(self, backup: Backup) -> Backup:
        if not backup.complete:
            return backup
        return replace(backup, remote=self._store.size_of_backup(backup.uuid) == backup.size_bytes)

    @staticmethod
    def _remote_after(backups: list[Backup], deleted: list[str]) -> int:
        return sum(1 for b in backups if b.complete and b.remote and b.uuid not in deleted)

    def _publish(
        self, success: bool, current: Plan | None, backups: list[Backup], archived: int, removed: int = 0
    ) -> None:
        remote = self._remote_after(backups, [])
        self._metrics.publish(
            success=success,
            newest_completed_timestamp=current.newest.completed_at.timestamp()
            if current and current.newest.completed_at
            else None,
            remote=remote - removed,
            local=current.local_count if current else 0,
            archived=archived,
        )
