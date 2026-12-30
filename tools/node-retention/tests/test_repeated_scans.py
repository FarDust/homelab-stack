"""The guard does not repeat futile scans, and relocated trees are not read (ADR section "Repeated scans (0.16.2)")."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
import typer

from node_retention import cli
from node_retention.adapters.local import LocalFileSystem
from node_retention.application import guard_backoff
from node_retention.application.planning import Planner, Ports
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


def _ports(fs: FakeFs) -> Ports:
    return Ports(
        fs=fs,
        procs=FakeProcs(),
        docker=FakeDocker(),
        clock=FakeClock(),
        jobs=FakeJobs(FakeLedger([])),
        evidence=FakeEvidence(), contents=FakeContents(), custody=FakeCustody(),
    )


class _FailingPrune(FakeFs):
    def prune_stale_files(self, path, cutoff_ts, open_paths):  # type: ignore[no-untyped-def]
        raise PermissionError(f"not permitted: {path}")


def test_a_failed_entry_that_cannot_move_the_floor_keeps_the_backoff_and_the_exit_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fs = _FailingPrune(root_free=4 * GIB)
    fs.add("/tmp/node-compile-cache", 7 * GIB, 60 * HOUR)
    fs.devices["/tmp"] = 77
    fs.stale["/tmp/node-compile-cache"] = 3 * 1024**2
    settings = make_settings(tmp_path, stale_file_units=[Path("/tmp/node-compile-cache")])
    monkeypatch.setattr(cli, "_ports", lambda _settings: _ports(fs))
    monkeypatch.setattr(cli, "TextfilePublisher", lambda *_args: FakePublisher())
    with pytest.raises(typer.Exit) as failure:
        cli._apply(settings, as_json=False)
    assert failure.value.exit_code == 1
    assert guard_backoff.holds_back(settings, free=4 * GIB, now=NOW + HOUR) is not None


def test_a_link_in_the_job_root_is_skipped_without_reading_its_target(tmp_path: Path) -> None:
    fs = FakeFs(root_free=20 * GIB)
    link = "/dev/shm/agent-jobs/relocated"
    fs.add(link, 0, 60 * HOUR)
    fs.symlinks[link] = "/tmp/frost-shm-relocated/relocated"
    fs.add("/dev/shm/agent-jobs/idle", GIB, 60 * HOUR)
    read: list[str] = []
    fs.on_stats = read.append
    plan = Planner(make_settings(tmp_path), _ports(fs)).build_shm()
    assert [c.path for c in plan.candidates] == ["/dev/shm/agent-jobs/idle"]
    assert link not in read
    assert {s.path: s.reason for s in plan.skipped}[link] == "a link; its target is not read"


def test_stale_files_of_another_user_are_not_counted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cache = tmp_path / "cache"
    cache.mkdir()
    cached = cache / "entry"
    cached.write_bytes(b"x" * 8192)
    os.utime(cached, (NOW - 60 * HOUR, NOW - 60 * HOUR))
    fs = LocalFileSystem(PROTECTED)
    cutoff = NOW - 24 * HOUR
    assert fs.stale_files(cache.as_posix(), cutoff).count == 1
    other = os.getuid() + 1
    monkeypatch.setattr("node_retention.adapters.local.os.getuid", lambda: other)
    assert fs.stale_files(cache.as_posix(), cutoff).count == 0
    assert fs.prune_stale_files(cache.as_posix(), cutoff, set) == 0
    assert cached.exists()


def test_a_foreign_file_in_an_own_directory_is_still_counted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cached = tmp_path / "entry"
    cached.write_bytes(b"x" * 8192)
    os.utime(cached, (NOW - 60 * HOUR, NOW - 60 * HOUR))
    real_stat = os.stat
    other = os.getuid() + 1

    def stat_directory_as_own(path, **kwargs):  # type: ignore[no-untyped-def]
        fields = list(real_stat(path, **kwargs))
        fields[4] = other
        return os.stat_result(fields)

    monkeypatch.setattr("node_retention.adapters.local.os.getuid", lambda: other)
    monkeypatch.setattr("node_retention.adapters.local.os.stat", stat_directory_as_own)
    assert LocalFileSystem(PROTECTED).stale_files(tmp_path.as_posix(), NOW - 24 * HOUR).count == 1
