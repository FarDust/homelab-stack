"""A tree that changes while it is read: a vanished entry is activity, other errors keep that tree only.

Decision record: docs/adr/node_disk_retention_adr.md, "Trees that change while they are read".
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from node_retention import cli
from node_retention.adapters.local import LocalFileSystem
from node_retention.application.applying import Applier
from node_retention.application.planning import Planner, Ports
from node_retention.domain.errors import IncompleteTreeError, TreeChangedError
from node_retention.domain.models import Outcome
from tests.fakes import (
    GIB,
    HOUR,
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

ROOT = "/dev/shm/agent-jobs"
linux_only = pytest.mark.skipif(sys.platform != "linux", reason="adapter targets Linux")


def _ports(fs: FakeFs, ledger: FakeLedger | None = None) -> Ports:
    return Ports(
        fs=fs,
        procs=FakeProcs(),
        docker=FakeDocker(),
        clock=FakeClock(),
        jobs=FakeJobs(ledger or FakeLedger([])),
        evidence=FakeEvidence(), contents=FakeContents(), custody=FakeCustody(),
    )


def _two_dead_trees(fail: Exception) -> FakeFs:
    fs = FakeFs(root_free=20 * GIB)
    fs.add(f"{ROOT}/busy-g1", 100, 30 * HOUR)
    fs.add(f"{ROOT}/done-g1", 100, 30 * HOUR)

    def on_stats(path: str) -> None:
        if path == f"{ROOT}/busy-g1":
            raise fail

    fs.on_stats = on_stats
    return fs


@linux_only
def test_an_entry_removed_between_listing_and_stat_marks_the_tree_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: a job's temp file (`.cpeak.n`) vanished mid-walk and failed the whole guard run."""
    root = tmp_path / "job"
    root.mkdir()
    (root / ".cpeak.n").write_text("peak")
    (root / "kept.bin").write_bytes(b"x" * 4096)
    real = os.lstat

    def lstat(path: str, *args: object, **kw: object) -> os.stat_result:
        if str(path).endswith(".cpeak.n"):
            os.unlink(path)  # the job renames its temp file away between the listing and the stat
        return real(path, *args, **kw)

    monkeypatch.setattr(os, "lstat", lstat)
    with pytest.raises(TreeChangedError, match="entry vanished while the tree was read") as failure:
        LocalFileSystem(PROTECTED).stats(str(root))
    assert isinstance(failure.value.__cause__, FileNotFoundError)


@linux_only
def test_a_subdirectory_removed_before_it_is_listed_marks_the_tree_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "job"
    (root / "build" / "obj").mkdir(parents=True)
    real = os.scandir

    def scandir(path: str, *args: object, **kw: object) -> os.ScandirIterator[str]:
        if str(path).endswith("obj"):
            os.rmdir(path)
        return real(path, *args, **kw)

    monkeypatch.setattr(os, "scandir", scandir)
    with pytest.raises(TreeChangedError, match="directory vanished while the tree was read"):
        LocalFileSystem(PROTECTED).stats(str(root))


@linux_only
def test_a_missing_root_is_unknown_not_activity(tmp_path: Path) -> None:
    with pytest.raises(IncompleteTreeError, match="cannot stat candidate tree entry") as failure:
        LocalFileSystem(PROTECTED).stats(str(tmp_path / "gone"))
    assert not isinstance(failure.value, TreeChangedError)


def test_a_tree_that_changes_while_planned_is_kept_and_the_others_are_judged(tmp_path: Path) -> None:
    fs = _two_dead_trees(TreeChangedError(f"entry vanished while the tree was read: {ROOT}/busy-g1/.cpeak.n"))
    plan = Planner(make_settings(tmp_path), _ports(fs)).build_shm()
    assert {c.path for c in plan.candidates} == {f"{ROOT}/done-g1"}
    reasons = {s.path: s.reason for s in plan.skipped}
    assert reasons[f"{ROOT}/busy-g1"].startswith("changed while it was read, in use")


def test_an_unreadable_tree_is_kept_and_the_others_are_judged(tmp_path: Path) -> None:
    fs = _two_dead_trees(IncompleteTreeError(f"cannot stat candidate tree entry: {ROOT}/busy-g1/locked"))
    plan = Planner(make_settings(tmp_path), _ports(fs)).build_shm()
    assert {c.path for c in plan.candidates} == {f"{ROOT}/done-g1"}
    assert {s.path: s.reason for s in plan.skipped}[f"{ROOT}/busy-g1"].startswith("unreadable while judged, kept")


def test_a_tree_that_changes_during_the_removal_checks_is_kept_without_failing_the_run(tmp_path: Path) -> None:
    fs = FakeFs(root_free=20 * GIB)
    fs.add(f"{ROOT}/done-g1", 100, 30 * HOUR)
    settings, ports = make_settings(tmp_path), _ports(fs)
    plan = Planner(settings, ports).build_shm()
    assert [c.path for c in plan.candidates] == [f"{ROOT}/done-g1"]

    def vanish(path: str) -> None:
        raise TreeChangedError(f"entry vanished while the tree was read: {path}/.cpeak.n")

    fs.on_stats = vanish
    manifest = Applier(settings, ports, FakeLedger(), FakePublisher()).apply(plan, "changed", pid=1)
    assert manifest.entries[0].outcome is Outcome.SKIPPED_RECENT
    assert "changed during the removal checks" in (manifest.entries[0].detail or "")
    assert fs.removed == []


def test_the_guard_succeeds_above_the_floor_when_one_tree_changes_while_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fs = _two_dead_trees(TreeChangedError(f"entry vanished while the tree was read: {ROOT}/busy-g1/.cpeak.n"))
    settings, ports = make_settings(tmp_path), _ports(fs)
    monkeypatch.setattr(cli, "_settings", lambda: settings)
    monkeypatch.setattr(cli, "_ports", lambda s: ports)
    monkeypatch.setattr(cli, "TextfilePublisher", lambda directory, image: FakePublisher())
    monkeypatch.setattr(cli, "JsonlLedger", lambda path: FakeLedger())
    result = CliRunner().invoke(cli.app, ["guard"])
    assert result.exit_code == 0, result.output
    assert "shm-gc failed" not in result.output
    assert f"{ROOT}/done-g1" in fs.removed
    assert f"{ROOT}/busy-g1" not in fs.removed
