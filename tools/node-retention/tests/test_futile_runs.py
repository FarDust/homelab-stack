"""A run that frees nothing while root is under its floor fails (docs/adr/node_disk_retention_adr.md, 0.21.1)."""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from node_retention import cli
from node_retention.application.planning import Ports
from tests.fakes import (
    GIB,
    HOUR,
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


def _run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fs: FakeFs, *args: str):
    settings = make_settings(tmp_path, textfile_dir=tmp_path / "tf")
    ledger = FakeLedger()
    ports = Ports(
        fs=fs,
        procs=FakeProcs(),
        docker=FakeDocker(),
        clock=FakeClock(),
        jobs=FakeJobs(ledger),
        evidence=FakeEvidence(), contents=FakeContents(), custody=FakeCustody(),
    )
    monkeypatch.setattr(cli, "_settings", lambda: settings)
    monkeypatch.setattr(cli, "_ports", lambda _settings: ports)
    monkeypatch.setattr(cli, "TextfilePublisher", lambda *_args, **_kwargs: FakePublisher())
    monkeypatch.setattr(cli, "JsonlLedger", lambda _path: ledger)
    return CliRunner().invoke(cli.app, list(args))


@pytest.mark.parametrize("args", [("apply",), ("guard",), ("guard", "--no-collect-shm"), ("shm-gc",)])
def test_nothing_freed_under_the_floor_is_a_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, args: tuple[str, ...]
) -> None:
    result = _run(monkeypatch, tmp_path, FakeFs(root_free=4 * GIB), *args)
    assert result.exit_code == cli.EXIT_FLOOR_UNMET == 3, result.output


@pytest.mark.parametrize("args", [("apply",), ("guard", "--no-collect-shm"), ("shm-gc",)])
def test_nothing_to_free_above_the_floor_is_a_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, args: tuple[str, ...]
) -> None:
    result = _run(monkeypatch, tmp_path, FakeFs(root_free=20 * GIB), *args)
    assert result.exit_code == 0, result.output


def test_a_guard_that_holds_back_under_the_floor_still_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    codes = [
        _run(monkeypatch, tmp_path, FakeFs(root_free=4 * GIB), "guard", "--no-collect-shm").exit_code for _ in range(2)
    ]
    assert codes == [3, 3]


def test_a_collector_that_freed_something_succeeds_under_the_floor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fs = FakeFs(root_free=4 * GIB)
    fs.add("/dev/shm/agent-jobs/old", 100 * 1024**2, 30 * HOUR)
    result = _run(monkeypatch, tmp_path, fs, "shm-gc")
    assert result.exit_code == 0, result.output


def test_a_failed_check_wins_over_nothing_freed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "_watch_docker", lambda *_args: False)
    result = _run(monkeypatch, tmp_path, FakeFs(root_free=4 * GIB), "guard", "--no-collect-shm")
    assert result.exit_code == 1, result.output


def test_an_apply_that_frees_only_tmpfs_fails_under_the_floor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class SeparateTmpfs(FakeFs):
        def free_bytes(self, path: str) -> int:
            return 4 * GIB

    fs = SeparateTmpfs(root_free=4 * GIB)
    fs.add("/dev/shm/agent-jobs/old", 100 * 1024**2, 30 * HOUR)
    result = _run(monkeypatch, tmp_path, fs, "apply")
    assert not fs.exists("/dev/shm/agent-jobs/old")
    assert result.exit_code == cli.EXIT_FLOOR_UNMET, result.output
