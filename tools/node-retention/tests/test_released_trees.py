"""Finished tmpfs trees that a person released after storing their commits and receipts elsewhere."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from node_retention.application.applying import Applier
from node_retention.application.planning import Planner, Ports
from node_retention.config import Settings
from node_retention.domain.models import Outcome, Plan
from node_retention.domain.release import TmpfsRelease
from tests.fakes import (
    GIB,
    HOUR,
    NOW,
    FakeClock,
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
        custody=custody, evidence=FakeEvidence(),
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


def test_the_release_is_read_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NODE_RETENTION_SHM_RELEASE", TmpfsRelease.model_validate(release()).model_dump_json())
    found = Settings().shm_release
    assert found is not None and set(found.trees) == {NAME}
