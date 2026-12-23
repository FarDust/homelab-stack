from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from pterodactyl_backup_retention.application import RetentionService
from pterodactyl_backup_retention.domain import Backup, RetentionError

NOW = datetime(2026, 12, 16, 7, 0, tzinfo=UTC)


def backup(uuid: str, days_ago: float, size: int = 100, *, locked: bool = False, ok: bool = True) -> Backup:
    created = NOW - timedelta(days=days_ago)
    return Backup(uuid, size, created, created + timedelta(minutes=2) if ok else None, ok, locked)


class FakePanel:
    def __init__(self, backups: list[Backup]) -> None:
        self.backups = backups
        self.deleted: list[str] = []

    def list_backups(self) -> list[Backup]:
        return list(self.backups)

    def delete_backup(self, uuid: str) -> None:
        self.deleted.append(uuid)


class FakeStore:
    def __init__(self, objects: dict[str, int], archive_size: int | None = None) -> None:
        self.objects = objects
        self.archive_size = archive_size
        self.archived: list[str] = []

    def size_of_backup(self, uuid: str) -> int | None:
        return self.objects.get(uuid)

    def archive_backup(self, uuid: str) -> int:
        self.archived.append(uuid)
        return self.archive_size if self.archive_size is not None else self.objects[uuid]


class FakeMetrics:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    def publish(self, **kwargs: object) -> None:
        self.calls.append(kwargs)


def service(panel: FakePanel, store: FakeStore) -> tuple[RetentionService, FakeMetrics]:
    metrics = FakeMetrics()
    return RetentionService(panel, store, metrics, clock=lambda: NOW), metrics


FOUR = [backup("a", 0.1), backup("b", 2), backup("c", 4), backup("d", 6)]
OBJECTS = {"a": 100, "b": 100, "c": 100, "d": 100}


def test_dry_run_changes_nothing_but_reports_victims() -> None:
    panel, store = FakePanel(FOUR), FakeStore(OBJECTS)
    svc, metrics = service(panel, store)
    result = svc.run(keep=2, max_age=timedelta(hours=30), execute=False)
    assert [v.uuid for v in result.plan.archive_then_delete] == ["c", "d"]
    assert panel.deleted == [] and store.archived == []
    assert metrics.calls[-1]["success"] is True


def test_execute_archives_before_deleting() -> None:
    panel, store = FakePanel(FOUR), FakeStore(OBJECTS)
    svc, _ = service(panel, store)
    result = svc.run(keep=2, max_age=timedelta(hours=30), execute=True)
    assert store.archived == ["c", "d"] and panel.deleted == ["c", "d"]
    assert result.remote == 2


def test_archive_size_mismatch_keeps_the_panel_record() -> None:
    panel, store = FakePanel(FOUR), FakeStore(OBJECTS, archive_size=1)
    svc, metrics = service(panel, store)
    with pytest.raises(RetentionError, match="archive size mismatch"):
        svc.run(keep=2, max_age=timedelta(hours=30), execute=True)
    assert panel.deleted == []
    assert metrics.calls[-1]["success"] is False


def test_backup_without_gcs_object_counts_as_local_and_is_never_deleted() -> None:
    panel, store = FakePanel(FOUR), FakeStore({"b": 100, "c": 100, "d": 100})
    svc, _ = service(panel, store)
    result = svc.run(keep=2, max_age=timedelta(hours=72), execute=False)
    # "a" has no object so it counts as local; the newest verified remote is "b", only "d" is beyond keep=2.
    assert result.plan.newest.uuid == "b" and result.plan.local_count == 1
    assert [v.uuid for v in result.plan.archive_then_delete] == ["d"] and panel.deleted == []


def test_stale_newest_is_a_failure_and_publishes_failure() -> None:
    panel, store = FakePanel([backup("a", 3)]), FakeStore({"a": 100})
    svc, metrics = service(panel, store)
    with pytest.raises(RetentionError, match="older than"):
        svc.run(keep=2, max_age=timedelta(hours=30), execute=True)
    assert metrics.calls[-1]["success"] is False


def test_locked_backups_are_kept() -> None:
    backups = [backup("a", 0.1), backup("b", 2), backup("c", 4, locked=True)]
    panel, store = FakePanel(backups), FakeStore({"a": 100, "b": 100, "c": 100})
    svc, _ = service(panel, store)
    svc.run(keep=2, max_age=timedelta(hours=30), execute=True)
    assert panel.deleted == []


def test_no_remote_backup_fails() -> None:
    svc, _ = service(FakePanel([backup("a", 0.1)]), FakeStore({}))
    with pytest.raises(RetentionError, match="no complete remote"):
        svc.run(keep=2, max_age=timedelta(hours=30), execute=False)
