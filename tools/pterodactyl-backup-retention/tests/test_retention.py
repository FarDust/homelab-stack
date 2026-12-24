from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from pterodactyl_backup_retention.application import Result, RetentionService
from pterodactyl_backup_retention.domain import Backup, RetentionError, StoredObject
from pterodactyl_backup_retention.ports import PanelPort

NOW = datetime(2026, 12, 16, 7, 0, tzinfo=UTC)
AGES = {"a": 0.1, "b": 2, "c": 4, "d": 6}


def backup(uuid: str, size: int = 100, *, locked: bool = False, ok: bool = True) -> Backup:
    created = NOW - timedelta(days=AGES[uuid])
    return Backup(uuid, size, created, created + timedelta(minutes=2) if ok else None, ok, locked)


def stored(uuid: str, *, crc: str = "", live: bool = True, size: int = 100) -> StoredObject:
    return StoredObject(uuid, size, crc or f"crc-{uuid}", NOW - timedelta(days=AGES[uuid]), f"gen-{uuid}", live)


class World:
    """Panel, store and metrics fakes that share one ordered event list."""

    def __init__(self, backups: str = "abcd", source: str = "abcd", archive: str = "") -> None:
        self.backups = [backup(u) for u in backups]
        self.source = [stored(u) for u in source]
        self.archive_objects = {u: stored(u) for u in archive}
        self.events: list[str] = []
        self.published: list[dict[str, object]] = []
        self.broken_copies: set[str] = set()
        self.panel_error: Exception | None = None

    def connect_panel(self) -> PanelPort:
        self.events.append("connect")
        if self.panel_error:
            raise self.panel_error
        return self

    def list_backups(self) -> list[Backup]:
        return list(self.backups)

    def delete_backup(self, uuid: str) -> None:
        self.events.append(f"delete {uuid}")

    def list_source(self) -> list[StoredObject]:
        return list(self.source)

    def list_archive(self) -> list[StoredObject]:
        return list(self.archive_objects.values())

    def archive(self, item: StoredObject) -> StoredObject:
        self.events.append(f"archive {item.uuid}")
        return replace(item, crc32c="other") if item.uuid in self.broken_copies else item

    def publish(self, **values: object) -> None:
        self.published.append(values)

    def run(self, *, execute: bool = True, hours: int = 30) -> Result:
        service = RetentionService(self.connect_panel, self, self, clock=lambda: NOW)
        return service.run(keep=2, max_age=timedelta(hours=hours), execute=execute)

    @property
    def deleted(self) -> list[str]:
        return [e for e in self.events if e.startswith("delete")]


def test_dry_run_changes_nothing_but_reports_the_work() -> None:
    world = World()
    result = world.run(execute=False)
    assert result.pending == ("d", "c", "b", "a")
    assert [v.uuid for v in result.plan.delete] == ["c", "d"]
    assert world.events == ["connect"]
    assert world.published == []


def test_every_backup_is_archived_before_the_panel_is_contacted() -> None:
    world = World()
    result = world.run()
    assert world.events == [
        "archive d", "archive c", "archive b", "archive a", "connect", "delete c", "delete d",
    ]  # fmt: skip
    assert result.remote == 2
    assert world.published[-1]["unarchived"] == 0


def test_unreachable_panel_or_custody_still_archives_and_reports_failure() -> None:
    world = World("abc", "abc", archive="c")
    world.panel_error = RetentionError("trust-agent client key retrieval refused with HTTP 502")
    with pytest.raises(RetentionError, match="502"):
        world.run()
    assert world.events == ["archive b", "archive a", "connect"]
    published = world.published[-1]
    assert (published["success"], published["archived"], published["unarchived"]) == (False, 2, 0)
    assert published["newest_completed"] == stored("a").created_at


def test_backup_the_panel_already_deleted_is_rescued() -> None:
    world = World("ab", "ab", archive="ab")
    world.source.append(stored("c", live=False))
    result = world.run()
    assert result.archived == ("c",)
    assert result.remote == 2


def test_live_version_wins_over_a_deleted_one() -> None:
    world = World("ab", "ab", archive="a")
    world.source.append(replace(stored("b", crc="old", live=False), created_at=NOW))
    world.archive = lambda item: (world.events.append(item.crc32c), item)[1]  # type: ignore[method-assign]
    world.run()
    assert world.events == ["crc-b", "connect"]


def test_archived_backups_are_not_copied_again() -> None:
    world = World(archive="abcd")
    assert world.run().archived == ()
    assert world.deleted == ["delete c", "delete d"]


def test_bad_copy_stops_the_deletes_but_not_the_other_copies() -> None:
    world = World()
    world.broken_copies = {"d"}
    with pytest.raises(RetentionError, match="archive copy of d differs"):
        world.run()
    assert world.events == ["archive d", "archive c", "archive b", "archive a"]
    assert world.published[-1]["success"] is False
    assert world.published[-1]["unarchived"] == 1


@pytest.mark.parametrize("uuid", ["a", "c"])
def test_archive_copy_with_other_content_fails_the_run_before_any_delete(uuid: str) -> None:
    world = World(archive="acd")
    world.archive_objects[uuid] = stored(uuid, crc="other")
    with pytest.raises(RetentionError, match=f"archive copy of {uuid} has other content"):
        world.run()
    assert world.events == ["archive b"]
    assert world.published[-1]["unarchived"] == 1


def test_backup_without_gcs_object_counts_as_local_and_is_never_deleted() -> None:
    world = World(source="bcd")
    result = world.run(execute=False, hours=72)
    assert result.plan.newest.uuid == "b" and result.plan.local_count == 1 and result.remote == 3
    assert [v.uuid for v in result.plan.delete] == ["d"]


def test_stale_newest_is_a_failure_but_the_copy_is_kept() -> None:
    world = World("b", "b")
    with pytest.raises(RetentionError, match="older than"):
        world.run()
    assert world.events == ["archive b", "connect"]
    assert world.published[-1]["success"] is False


def test_locked_and_incomplete_backups_are_kept() -> None:
    world = World("ab", "abc")
    world.backups += [backup("c", locked=True), backup("d", ok=False)]
    world.run()
    assert world.deleted == []


def test_object_of_an_incomplete_backup_is_not_reported_as_the_newest() -> None:
    world = World("", "a")
    world.backups = [backup("a", ok=False)]
    with pytest.raises(RetentionError, match="no complete remote"):
        world.run()
    assert (world.published[-1]["newest_completed"], world.published[-1]["remote"]) == (None, 0)
