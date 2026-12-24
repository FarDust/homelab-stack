"""Regressions fixed in 0.17.2 (docs/adr/node_disk_retention_adr.md, "One result per kind of run")."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
import typer

from node_retention import cli
from node_retention.adapters import docker_cli
from node_retention.adapters.docker_cli import DockerCli
from node_retention.adapters.local import LocalFileSystem
from node_retention.application.planning import Planner, Ports
from node_retention.domain.errors import IncompleteTreeError, LedgerUnreadableError, TreeChangedError
from node_retention.domain.rules import running_job_paths
from tests.fakes import (
    DAY,
    GIB,
    HOUR,
    FakeClock,
    FakeCustody,
    FakeDocker,
    FakeFs,
    FakeJobs,
    FakeLedger,
    FakeProcs,
    FakePublisher,
    make_settings,
)

RUN = "node_retention_run.prom"
SHM_RUN = "node_retention_shm_run.prom"
FAILED = 'node_retention_last_run_success{host="node-a"} 0'
SHM_OK = 'node_retention_last_run_success{host="node-a",scope="shm"} 1'
SHM_FAILED = 'node_retention_last_run_success{host="node-a",scope="shm"} 0'


def _ports(fs: FakeFs, docker: FakeDocker | None = None) -> Ports:
    return Ports(
        fs=fs,
        procs=FakeProcs(),
        docker=docker or FakeDocker(),
        clock=FakeClock(),
        jobs=FakeJobs(FakeLedger([])),
        custody=FakeCustody(),
    )


# -- notes in the job ledger ---------------------------------------------------------------------------------------


def _row(event: str, **fields: object) -> dict[str, object]:
    return {"event": event, "id": "job-1", **fields}


def test_a_note_does_not_remove_the_protection_of_a_running_job() -> None:
    rows = [_row("start", where_fs="/tmp/job", pid=7), _row("note", what="still building")]
    assert running_job_paths(rows, lambda pid: True) == {"/tmp/job"}


def test_a_note_does_not_renew_the_protection_of_a_finished_job() -> None:
    rows = [_row("start", where_fs="/tmp/job", pid=7), _row("end"), _row("note", where_fs="/tmp/job", pid=7)]
    assert running_job_paths(rows, lambda pid: True) == set()


def test_a_note_before_the_start_row_does_not_hide_it() -> None:
    rows = [_row("note", what="queued"), _row("start", where_fs="/tmp/job", pid=7)]
    assert running_job_paths(rows, lambda pid: True) == {"/tmp/job"}


# -- caches that cannot be read ------------------------------------------------------------------------------------


@pytest.mark.parametrize("error", [TreeChangedError("entry vanished"), IncompleteTreeError("cannot stat")])
@pytest.mark.parametrize("unit", ["/h/.cache/busy", "/h/.cache/stale"])
def test_one_unreadable_cache_is_kept_and_the_plan_goes_on(
    tmp_path: Path, error: IncompleteTreeError, unit: str
) -> None:
    fs = FakeFs(root_free=4 * GIB)
    for name in ("busy", "idle", "stale"):
        fs.add(f"/h/.cache/{name}", GIB, 60 * HOUR)

    def on_stats(path: str) -> None:
        if path == unit:
            raise error

    fs.on_stats = on_stats
    settings = make_settings(
        tmp_path,
        cache_units=[Path("/h/.cache/busy"), Path("/h/.cache/idle")],
        cache_roots=[],
        stale_file_units=[Path("/h/.cache/stale")],
    )
    plan = Planner(settings, _ports(fs)).build()
    assert "/h/.cache/idle" in {c.path for c in plan.candidates}
    assert unit not in {c.path for c in plan.candidates}
    assert unit in {s.path for s in plan.skipped}


def test_a_stale_unit_that_cannot_be_listed_is_kept_and_the_plan_goes_on(tmp_path: Path) -> None:
    class Unlistable(FakeFs):
        def stale_files(self, path, cutoff_ts):  # type: ignore[no-untyped-def]
            raise IncompleteTreeError(f"cannot list {path}")

    fs = Unlistable(root_free=4 * GIB)
    fs.add("/h/.cache/stale", GIB, 60 * HOUR)
    settings = make_settings(tmp_path, stale_file_units=[Path("/h/.cache/stale")])
    plan = Planner(settings, _ports(fs)).build()
    assert "/h/.cache/stale" in {s.path for s in plan.skipped}


# -- one process scan for many files -------------------------------------------------------------------------------


def _stale_tree(root: Path, count: int) -> list[Path]:
    files = [root / f"f{n}" for n in range(count)]
    for path in files:
        path.write_text("old")
        os.utime(path, (1, 1))
    return files


def test_stale_prune_does_not_scan_processes_for_every_file(tmp_path: Path) -> None:
    files = _stale_tree(tmp_path, 50)
    scans: list[int] = []

    def open_paths() -> set[str]:
        scans.append(1)
        return {str(files[3])}

    assert LocalFileSystem(open_files_max_age_s=3600).prune_stale_files(str(tmp_path), 2, open_paths) > 0
    assert len(scans) == 1
    assert [p for p in files if p.exists()] == [files[3]]


def test_stale_prune_scans_again_once_the_answer_is_old(tmp_path: Path) -> None:
    files = _stale_tree(tmp_path, 3)
    scans: list[int] = []

    def open_paths() -> set[str]:
        scans.append(1)
        return set() if len(scans) == 1 else {str(p) for p in files}

    LocalFileSystem(open_files_max_age_s=0).prune_stale_files(str(tmp_path), 2, open_paths)
    assert len(scans) == 3
    assert len([p for p in files if p.exists()]) == 2


def test_stale_prune_passes_over_a_file_that_vanished(tmp_path: Path) -> None:
    files = _stale_tree(tmp_path, 2)

    def open_paths() -> set[str]:
        files[0].unlink(missing_ok=True)
        return set()

    LocalFileSystem().prune_stale_files(str(tmp_path), 2, open_paths)
    assert not any(p.exists() for p in files)


# -- one result per kind of run ------------------------------------------------------------------------------------


def _shm_cli(monkeypatch: pytest.MonkeyPatch, ports: Ports, publisher: FakePublisher) -> None:
    monkeypatch.setattr(cli, "_ports", lambda _settings: ports)
    monkeypatch.setattr(cli, "TextfilePublisher", lambda *_args: publisher)


def test_a_successful_shm_gc_keeps_the_result_of_a_failed_apply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fs = FakeFs(root_free=20 * GIB)
    fs.add("/h/ci/dashboard-a", 10, 30 * DAY)
    fs.add("/dev/shm/agent-jobs/idle", GIB, 60 * HOUR)
    fs.refuse_removal.add("/h/ci/dashboard-a")
    publisher = FakePublisher()
    _shm_cli(monkeypatch, _ports(fs), publisher)
    settings = make_settings(tmp_path)
    with pytest.raises(typer.Exit):
        cli._apply(settings, as_json=False)
    assert FAILED in publisher.files[RUN]
    fs.add("/dev/shm/agent-jobs/idle-2", GIB, 60 * HOUR)
    cli._shm_gc(settings, dry_run=False, as_json=False)
    assert fs.removed[-1] == "/dev/shm/agent-jobs/idle-2"
    assert FAILED in publisher.files[RUN]
    assert SHM_OK in publisher.files[SHM_RUN]
    assert "owner_notice" not in publisher.files[SHM_RUN]


def test_an_aborted_shm_gc_is_a_failed_run_until_the_next_good_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Unreadable:
        skipped_lines: list[int] = []  # noqa: RUF012

        def rows(self) -> list[dict[str, object]]:
            raise LedgerUnreadableError("ledger is unreadable")

    good = _ports(FakeFs(root_free=20 * GIB))
    bad = Ports(fs=good.fs, procs=good.procs, docker=good.docker, clock=good.clock, jobs=Unreadable())
    publisher = FakePublisher()
    settings = make_settings(tmp_path)
    _shm_cli(monkeypatch, bad, publisher)
    with pytest.raises(LedgerUnreadableError):
        cli._shm_gc(settings, dry_run=False, as_json=False)
    assert SHM_FAILED in publisher.files[SHM_RUN]
    _shm_cli(monkeypatch, good, publisher)
    cli._shm_gc(settings, dry_run=False, as_json=False)
    assert SHM_OK in publisher.files[SHM_RUN]
    assert RUN not in publisher.files


def test_an_shm_gc_without_work_or_as_a_dry_run_publishes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fs = FakeFs(root_free=20 * GIB)
    publisher = FakePublisher()
    _shm_cli(monkeypatch, _ports(fs), publisher)
    settings = make_settings(tmp_path)
    cli._shm_gc(settings, dry_run=False, as_json=False)
    fs.add("/dev/shm/agent-jobs/idle", GIB, 60 * HOUR)
    cli._shm_gc(settings, dry_run=True, as_json=False)
    assert publisher.files == {} and fs.removed == []


# -- build cache that the prune can remove -------------------------------------------------------------------------


def _record(size: str, used: str | None, *, shared: str = "false", reclaimable: str = "true", kind: str = "regular") -> str:
    lines = [
        "ID:           abc",
        "Parents:",
        " - parent",
        "Created at:   2026-12-01 17:55:31.432385765 +0000 UTC",
        "Mutable:      false",
        f"Reclaimable:  {reclaimable}",
        f"Shared:       {shared}",
        f"Size:         {size}",
        "Description:  [2/4] COPY ID: Size: text",
        "Usage count:  1",
    ]
    if used is not None:
        lines.append(f"Last used:    {used}")
    return "\n".join([*lines, f"Type:         {kind}"])


SUMMARY = "Shared:\t\t10GB\nPrivate:\t5GB\nReclaimable:\t15GB\nTotal:\t\t15GB"


def test_only_build_cache_the_prune_can_remove_is_reclaimable(monkeypatch: pytest.MonkeyPatch) -> None:
    listing = "\n\n".join(
        [
            _record("1GB", "8 days ago"),
            _record("2GB", "3 weeks ago"),
            _record("4GB", None),
            _record("100GB", "2 hours ago"),
            _record("100GB", "About an hour ago"),
            _record("100GB", "Less than a second ago"),
            _record("100GB", "6 days ago"),
            _record("100GB", "9 days ago", shared="true"),
            _record("100GB", "9 days ago", reclaimable="false"),
            _record("100GB", "9 days ago", kind="internal"),
            SUMMARY,
        ]
    )
    asked: list[list[str]] = []

    def run(command: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        asked.append(command)
        return subprocess.CompletedProcess(command, 0, listing, "")

    monkeypatch.setattr(docker_cli.subprocess, "run", run)
    assert DockerCli("helper").build_cache_reclaimable(168) == 7 * 1000**3
    assert asked == [["docker", "buildx", "du", "--verbose"]]


def test_an_unknown_build_cache_listing_is_an_error_not_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    listing = _record("1GB", "a while back")
    monkeypatch.setattr(
        docker_cli.subprocess, "run", lambda command, **_kw: subprocess.CompletedProcess(command, 0, listing, "")
    )
    with pytest.raises(ValueError, match="unknown build cache age"):
        DockerCli("helper").build_cache_reclaimable(168)


def test_the_planner_asks_for_the_age_that_the_prune_uses(tmp_path: Path) -> None:
    docker = FakeDocker(cache=7)
    settings = make_settings(tmp_path, docker_build_cache_days=9)
    Planner(settings, _ports(FakeFs(root_free=20 * GIB), docker)).build()
    assert docker.cache_age_asked == 9 * 24
