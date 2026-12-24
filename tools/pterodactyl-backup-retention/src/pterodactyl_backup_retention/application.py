"""Retention use case: archive every backup first, then trim the Panel to the newest ones.

Archiving needs only the object store. The Panel deletes the oldest backup, object included, when it reaches its
limit, so a Panel or trust-agent outage may delay the trimming but must never delay the archive copy; as decided in
docs/adr/pterodactyl_gcs_backup_proposal_adr.md.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta

from pterodactyl_backup_retention.domain import (
    Backup,
    Plan,
    RetentionError,
    StoredObject,
    live_objects,
    pending_archive,
    plan,
)
from pterodactyl_backup_retention.ports import MetricsPort, ObjectStorePort, PanelPort


@dataclass(frozen=True, slots=True)
class Result:
    plan: Plan
    pending: tuple[str, ...]
    archived: tuple[str, ...]
    deleted: tuple[str, ...]
    remote: int


@dataclass(slots=True)
class _Progress:
    """What is known so far, so that a failed run still reports it."""

    live: dict[str, StoredObject] = field(default_factory=dict)
    unarchived: int | None = None
    archived: list[str] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)
    plan: Plan | None = None


class RetentionService:
    def __init__(
        self,
        connect_panel: Callable[[], PanelPort],
        store: ObjectStorePort,
        metrics: MetricsPort,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._connect_panel = connect_panel
        self._store = store
        self._metrics = metrics
        self._clock = clock

    def run(self, *, keep: int, max_age: timedelta, execute: bool) -> Result:
        progress = _Progress()
        try:
            result = self._run(progress, keep=keep, max_age=max_age, execute=execute)
        except Exception:
            self._publish(False, progress)
            raise
        self._publish(True, progress)
        return result

    def _run(self, progress: _Progress, *, keep: int, max_age: timedelta, execute: bool) -> Result:
        source = self._store.list_source()
        progress.live = live_objects(source)
        archive = {o.uuid: o for o in self._store.list_archive()}
        pending = pending_archive(source, archive)
        progress.unarchived = len(pending)
        if execute:
            self._archive(pending, archive, progress)

        panel = self._connect_panel()
        backups = [self._classify(b, progress.live) for b in panel.list_backups()]
        progress.plan = current = plan(backups, keep=keep, max_age=max_age, now=self._clock())
        if current.stale:
            raise RetentionError(f"newest backup {current.newest.uuid} is older than {max_age}")
        if execute:
            for victim in current.delete:
                self._require_archived(progress.live[victim.uuid], archive)
                panel.delete_backup(victim.uuid)
                progress.deleted.append(victim.uuid)
        return Result(
            current,
            tuple(o.uuid for o in pending),
            tuple(progress.archived),
            tuple(progress.deleted),
            self._remote(progress),
        )

    def _archive(
        self, pending: tuple[StoredObject, ...], archive: dict[str, StoredObject], progress: _Progress
    ) -> None:
        """Copy everything that is missing; one bad object does not stop the others."""
        failures: list[str] = []
        for item in pending:
            try:
                copy = self._store.archive(item)
                if not copy.same_content(item):
                    raise RetentionError(f"archive copy of {item.uuid} differs from its source")
            except RetentionError as exc:
                failures.append(str(exc))
                continue
            archive[item.uuid] = copy
            progress.archived.append(item.uuid)
            progress.unarchived = len(pending) - len(progress.archived)
        if failures:
            raise RetentionError("; ".join(failures))

    @staticmethod
    def _require_archived(item: StoredObject, archive: dict[str, StoredObject]) -> None:
        copy = archive.get(item.uuid)
        if copy is None or not copy.same_content(item):
            raise RetentionError(f"no matching archive copy of {item.uuid}; panel record kept")

    @staticmethod
    def _classify(backup: Backup, live: dict[str, StoredObject]) -> Backup:
        if not backup.complete:
            return backup
        stored = live.get(backup.uuid)
        return replace(backup, remote=stored is not None and stored.size_bytes == backup.size_bytes)

    @staticmethod
    def _remote(progress: _Progress) -> int:
        return len(progress.live) - len(progress.deleted)

    def _publish(self, success: bool, progress: _Progress) -> None:
        # Without a Panel answer the newest live object still tells how fresh the backups are.
        newest = progress.plan.newest.completed_at if progress.plan else None
        if newest is None:
            newest = max((o.created_at for o in progress.live.values()), default=None)
        self._metrics.publish(
            success=success,
            newest_completed=newest,
            remote=self._remote(progress),
            local=progress.plan.local_count if progress.plan else 0,
            archived=len(progress.archived),
            unarchived=progress.unarchived,
        )
