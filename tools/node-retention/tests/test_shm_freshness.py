"""Collector success survives failures and is independent of healthy root checks."""

from pathlib import Path

import pytest
from typer.testing import CliRunner

from node_retention import cli
from node_retention.application.metrics import (
    CHECK_FILE,
    RUN_FILE,
    SHM_ATTEMPT_FILE,
    SHM_SUCCESS_FILE,
    render_shm_success_metrics,
)
from node_retention.application.planning import Ports
from tests.fakes import (
    GIB,
    HOUR,
    NOW,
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


@pytest.fixture
def collection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    settings = make_settings(tmp_path)
    fs = FakeFs(root_free=20 * GIB)
    ledger = FakeLedger()
    publisher = FakePublisher()
    ports = Ports(
        fs=fs, procs=FakeProcs(), docker=FakeDocker(), clock=FakeClock(),
        jobs=FakeJobs(ledger), evidence=FakeEvidence(), contents=FakeContents(), custody=FakeCustody(),
    )
    monkeypatch.setattr(cli, "_settings", lambda: settings)
    monkeypatch.setattr(cli, "_ports", lambda _: ports)
    monkeypatch.setattr(cli, "TextfilePublisher", lambda *_: publisher)
    monkeypatch.setattr(cli, "JsonlLedger", lambda *_, **__: FakeLedger())
    return settings, fs, ledger, publisher


def test_first_empty_collection_publishes_success(collection):
    settings, fs, _, publisher = collection
    assert SHM_SUCCESS_FILE not in publisher.files
    result = CliRunner().invoke(cli.app, ["shm-gc"])
    assert result.exit_code == 0, result.output
    assert publisher.files[SHM_SUCCESS_FILE] == render_shm_success_metrics(settings, now=NOW)
    assert not fs.removed
    assert CHECK_FILE not in publisher.files


@pytest.mark.parametrize("prior", [False, True])
def test_failed_scan_preserves_success_or_missing_state(collection, prior):
    settings, _, ledger, publisher = collection
    if prior:
        publisher.publish(SHM_SUCCESS_FILE, render_shm_success_metrics(settings, now=NOW - 3600))
    before = dict(publisher.files)
    ledger.unreadable = True
    result = CliRunner().invoke(cli.app, ["shm-gc"])
    assert result.exit_code != 0
    assert {k: v for k, v in publisher.files.items() if k != SHM_ATTEMPT_FILE} == before
    assert 'node_retention_shm_last_attempt_success{host="node-a"} 0' in publisher.files[SHM_ATTEMPT_FILE]


@pytest.mark.parametrize("dry_run", [False, True])
def test_guard_and_dry_run_do_not_refresh_stale_collection(collection, dry_run):
    settings, _, _, publisher = collection
    old = render_shm_success_metrics(settings, now=NOW - 3600)
    publisher.publish(SHM_SUCCESS_FILE, old)
    args = ["shm-gc", "--dry-run"] if dry_run else ["guard", "--no-collect-shm"]
    result = CliRunner().invoke(cli.app, args)
    assert result.exit_code == 0, result.output
    assert publisher.files[SHM_SUCCESS_FILE] == old
    assert (CHECK_FILE in publisher.files) is not dry_run
    assert SHM_ATTEMPT_FILE not in publisher.files


@pytest.mark.parametrize("failed", [False, True])
def test_apply_result_controls_success_publication(collection, failed):
    settings, fs, _, publisher = collection
    path = "/dev/shm/agent-jobs/finished-g1"
    fs.add(path, 100, 26 * HOUR)
    old = render_shm_success_metrics(settings, now=NOW - 3600)
    publisher.publish(SHM_SUCCESS_FILE, old)
    if failed:
        fs.refuse_removal.add(path)
    result = CliRunner().invoke(cli.app, ["shm-gc"])
    assert result.exit_code == (1 if failed else 0), result.output
    expected = old if failed else render_shm_success_metrics(settings, now=NOW)
    assert publisher.files[SHM_SUCCESS_FILE] == expected
    assert f'node_retention_shm_last_attempt_success{{host="node-a"}} {int(not failed)}' in publisher.files[SHM_ATTEMPT_FILE]


def test_publication_failure_is_not_success(collection, monkeypatch):
    _, _, _, publisher = collection

    def fail(name, text):
        raise OSError("textfile publication failed")

    monkeypatch.setattr(publisher, "publish", fail)
    result = CliRunner().invoke(cli.app, ["shm-gc"])
    assert result.exit_code != 0
    assert SHM_SUCCESS_FILE not in publisher.files


@pytest.mark.parametrize("prior", [False, True])
def test_protected_image_violation_is_failure_even_when_candidate_removed(collection, prior):
    settings, fs, _, publisher = collection
    settings.protected_image_refs = {"example/protected:1": "sha256:" + "a" * 64}
    path = "/dev/shm/agent-jobs/finished-g1"
    fs.add(path, 100, 26 * HOUR)
    old = render_shm_success_metrics(settings, now=NOW - 3600)
    if prior:
        publisher.publish(SHM_SUCCESS_FILE, old)

    result = CliRunner().invoke(cli.app, ["shm-gc"])

    assert fs.removed == [path], result.output
    assert result.exit_code == 1, result.output
    assert 'node_retention_last_run_success{host="node-a"} 0' in publisher.files[RUN_FILE]
    assert 'node_retention_shm_last_attempt_success{host="node-a"} 0' in publisher.files[SHM_ATTEMPT_FILE]
    if prior:
        assert publisher.files[SHM_SUCCESS_FILE] == old
    else:
        assert SHM_SUCCESS_FILE not in publisher.files
