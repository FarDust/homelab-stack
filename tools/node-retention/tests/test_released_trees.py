"""Finished tmpfs trees that a person released after storing their commits and receipts elsewhere."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from node_retention.adapters.local import LocalFileSystem
from node_retention.application.applying import Applier
from node_retention.application.planning import Planner, Ports
from node_retention.config import Settings
from node_retention.domain.models import Outcome, Plan
from node_retention.domain.release import TmpfsRelease
from tests.fakes import (
    GIB,
    HOUR,
    NOW,
    PROTECTED,
    FakeClock,
    FakeContents,
    FakeCustody,
    FakeDocker,
    FakeEvidence,
    FakeFs,
    FakeJobs,
    FakeLedger,
    FakeProcs,
    FakePublisher,
    make_settings,
)

NAME = "pc-full-0QC4pdpO"
TREE = f"/dev/shm/{NAME}"
CHECKED = datetime.fromtimestamp(NOW - 2 * HOUR, UTC)


def release(**changes: object) -> dict[str, object]:
    return {
        "released_by": "owner", "receipts": "archive", "verified_at": CHECKED.isoformat(),
        "until": (CHECKED + timedelta(days=7)).isoformat(), "trees": {NAME: "a" * 40}, **changes,
    }


def wire(tmp: Path, fs: FakeFs, record: dict[str, object], rows: list[dict[str, object]] | None = None) -> tuple[Settings, Ports]:
    custody = FakeCustody({TREE: "bare Git repository: its refs may be the only copy"})
    ports = Ports(
        fs=fs, procs=FakeProcs(), docker=FakeDocker(), clock=FakeClock(), jobs=FakeJobs(FakeLedger(rows or [])),
        custody=custody, evidence=FakeEvidence(), contents=FakeContents(),
    )
    return make_settings(tmp).model_copy(update={"shm_release": TmpfsRelease.model_validate(record)}), ports


def tree(written_h: float = 40, name: str = NAME) -> FakeFs:
    fs = FakeFs(100 * GIB)
    fs.add(f"/dev/shm/{name}", 1, written_h * HOUR, read_age_s=0)  # the check itself read every file
    return fs


def paths(plan: Plan) -> list[str]:
    return [c.path for c in plan.candidates]


def test_a_released_tree_goes_although_custody_would_keep_it(tmp_path: Path) -> None:
    fs = tree()
    settings, ports = wire(tmp_path, fs, release())
    plan = Planner(settings, ports).build_shm()
    assert paths(plan) == [TREE] and "released by owner" in plan.candidates[0].reason
    manifest = Applier(settings, ports, FakeLedger(), FakePublisher()).apply(plan, "r", 1)
    assert [e.outcome for e in manifest.entries] == [Outcome.DELETED]


@pytest.mark.parametrize(
    ("written_h", "changes"),
    [
        (1.5, {}),  # written after the check: the receipts may be incomplete
        (40, {"trees": {"pc-full-AAAAAAAA": "a" * 40}}),
        (40, {"verified_at": (CHECKED - timedelta(days=7)).isoformat(), "until": (CHECKED - timedelta(days=1)).isoformat()}),
        (40, {"verified_at": (CHECKED + timedelta(hours=3)).isoformat()}),  # in the future
    ],
)
def test_a_tree_outside_the_release_is_kept(tmp_path: Path, written_h: float, changes: dict[str, object]) -> None:
    settings, ports = wire(tmp_path, tree(written_h), release(**changes))
    assert paths(Planner(settings, ports).build_shm()) == []


def test_a_tree_in_use_is_kept(tmp_path: Path) -> None:
    settings, ports = wire(tmp_path, tree(), release())
    ports.procs.open = {f"{TREE}/log"}
    assert paths(Planner(settings, ports).build_shm()) == []


def test_a_write_after_the_plan_keeps_the_tree(tmp_path: Path) -> None:
    fs = tree()
    settings, ports = wire(tmp_path, fs, release())
    plan = Planner(settings, ports).build_shm()
    fs.add(TREE, 1, 0)
    manifest = Applier(settings, ports, FakeLedger(), FakePublisher()).apply(plan, "r", 1)
    assert [e.outcome for e in manifest.entries] == [Outcome.SKIPPED_RECENT] and fs.exists(TREE)


def job(event: str, job_id: str, where: str, hours_ago: float, pid: int, who: str = "tests") -> dict[str, object]:
    ts = datetime.fromtimestamp(NOW - hours_ago * HOUR, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"event": event, "id": job_id, "who": who, "pid": pid, "where": where, "ts": ts, "what": "x"}


@pytest.mark.parametrize(
    "rows",
    [
        [job("end", "j1", TREE, 40, 1), job("start", "j2", "/elsewhere", 1, 7)],
        [job("start", "j1", TREE, 40, 7), job("note", "j1", "/elsewhere", 39, 7)],
        [job("start", "j1", TREE, 40, 7, "unspecified"), job("deferred", "j1", "/elsewhere", 39, 7, "unspecified")],
    ],
)
def test_a_running_job_of_a_lane_that_named_the_tree_keeps_it(tmp_path: Path, rows: list[dict[str, object]]) -> None:
    settings, ports = wire(tmp_path, tree(), release(), rows)
    plan = Planner(settings, ports).build_shm()
    assert paths(plan) == [TREE]  # pid 7 is gone
    ports.procs.alive = {7}
    assert paths(Planner(settings, ports).build_shm()) == []
    manifest = Applier(settings, ports, FakeLedger(), FakePublisher()).apply(plan, "r", 1)
    assert manifest.entries[0].outcome is not Outcome.DELETED and ports.fs.exists(TREE)


def test_a_change_that_keeps_an_old_write_time_keeps_the_tree(tmp_path: Path) -> None:
    fs = tree()
    settings, ports = wire(tmp_path, fs, release())
    plan = Planner(settings, ports).build_shm()
    fs.changed[TREE] = NOW - 60
    assert paths(Planner(settings, ports).build_shm()) == []
    manifest = Applier(settings, ports, FakeLedger(), FakePublisher()).apply(plan, "r", 1)
    assert [e.outcome for e in manifest.entries] == [Outcome.SKIPPED_RECENT] and fs.exists(TREE)


@pytest.mark.parametrize(("head", "goes"), [("a" * 40, True), ("b" * 40, False), ("ref: refs/heads/main", True)])
def test_the_repository_must_hold_the_released_commit(tmp_path: Path, head: str, goes: bool) -> None:
    fs = tree()
    fs.records[f"{TREE}/verified.git/HEAD"] = head + "\n"
    settings, ports = wire(tmp_path, fs, release())
    assert paths(Planner(settings, ports).build_shm()) == ([TREE] if goes else [])


@pytest.mark.skipif(os.name == "nt", reason="needs POSIX change times")
def test_the_change_time_covers_a_copy_with_an_old_write_time(tmp_path: Path) -> None:
    (tmp_path / "old").write_text("x")
    os.utime(tmp_path / "old", (1, 1))
    os.utime(tmp_path, (1, 1))
    stats = LocalFileSystem(PROTECTED).stats(str(tmp_path))
    assert stats.newest_mtime == 1 and stats.newest_ctime > 1e9


def test_an_empty_release_is_none(tmp_path: Path) -> None:
    assert make_settings(tmp_path, shm_release="").shm_release is None


@pytest.mark.parametrize(
    "changes",
    [
        {"until": (CHECKED + timedelta(days=15)).isoformat()},
        {"until": CHECKED.isoformat()},
        {"until": "2027-01-05T00:00:00"},  # no time zone
        {"trees": {"../pc-full-AAAAAAAA": "a" * 40}},
        {"trees": {"other-tree": "a" * 40}},
        {"trees": {NAME: "abc"}},
        {"receipts": ""},
    ],
)
def test_a_wide_or_vague_release_is_refused(changes: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        TmpfsRelease.model_validate(release(**changes))


def test_the_release_is_read_from_the_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NODE_RETENTION_SHM_RELEASE", TmpfsRelease.model_validate(release()).model_dump_json())
    found = make_settings(tmp_path).shm_release
    assert found is not None and set(found.trees) == {NAME}
