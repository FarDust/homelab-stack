"""Scheduled guard and tmpfs collector have separate ownership; manual guard remains compatible."""

from pathlib import Path

import pytest
from typer.testing import CliRunner

from node_retention import cli
from node_retention.application.planning import Ports
from tests.fakes import (
    GIB,
    FakeClock,
    FakeDocker,
    FakeFs,
    FakeJobs,
    FakeLedger,
    FakeProcs,
    FakePublisher,
    make_settings,
)


@pytest.fixture
def guard_calls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    settings = make_settings(tmp_path, textfile_dir=tmp_path / "tf")
    fs = FakeFs(root_free=20 * GIB)
    ports = Ports(fs=fs, procs=FakeProcs(), docker=FakeDocker(), clock=FakeClock(), jobs=FakeJobs(FakeLedger()))
    calls = []
    monkeypatch.setattr(cli, "_settings", lambda: settings)
    monkeypatch.setattr(cli, "_ports", lambda _settings: ports)
    monkeypatch.setattr(cli, "TextfilePublisher", lambda *_args, **_kwargs: FakePublisher())
    monkeypatch.setattr(cli, "_shm_gc", lambda *args, **kwargs: calls.append(("shm", kwargs)))
    monkeypatch.setattr(cli, "_apply", lambda *args, **kwargs: calls.append(("apply", kwargs)))
    return fs, calls


@pytest.mark.parametrize("free,backoff,applies", [(20, None, False), (4, "six-hour backoff", False), (4, None, True)])
def test_scheduled_guard_leaves_tmpfs_to_dedicated_collector(
    guard_calls, monkeypatch: pytest.MonkeyPatch, free: int, backoff: str | None, applies: bool
) -> None:
    fs, calls = guard_calls
    fs.root_free = free * GIB
    monkeypatch.setattr(cli.guard_backoff, "holds_back", lambda *args, **kwargs: backoff)
    result = CliRunner().invoke(cli.app, ["guard", "--no-collect-shm"])
    # Held back under the floor: nothing was freed, so the run fails.
    assert result.exit_code == (cli.EXIT_FLOOR_UNMET if backoff else 0), result.output
    assert calls == ([("apply", {"as_json": False, "root_only": True})] if applies else [])


@pytest.mark.parametrize("args", [["guard"], ["guard", "--collect-shm"]])
def test_manual_guard_preserves_collection(guard_calls, args: list[str]) -> None:
    _, calls = guard_calls
    result = CliRunner().invoke(cli.app, args)
    assert result.exit_code == 0, result.output
    assert calls == [("shm", {"dry_run": False, "as_json": False})]


def test_manual_collection_failure_remains_failure(guard_calls, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*args, **kwargs):
        raise RuntimeError("collection failed")

    monkeypatch.setattr(cli, "_shm_gc", fail)
    result = CliRunner().invoke(cli.app, ["guard"])
    assert result.exit_code == 1
    assert "collection failed" in result.output


def test_standalone_collection_remains_available(guard_calls) -> None:
    _, calls = guard_calls
    result = CliRunner().invoke(cli.app, ["shm-gc"])
    assert result.exit_code == 0, result.output
    assert calls == [("shm", {"dry_run": False, "as_json": False})]
