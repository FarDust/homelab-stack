"""Canonical JRA marker parity and cache custody/liveness at planning and apply."""

import json
import os
from pathlib import Path

import pytest

from node_retention.adapters.local import LocalFileSystem
from node_retention.application.applying import Applier
from node_retention.application.cache_marker import read_cache_marker
from node_retention.application.planning import Planner, Ports
from node_retention.domain.cache_marker import parse_cache_marker
from node_retention.domain.errors import IncompleteTreeError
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

CONTRACT = json.loads((Path(__file__).parent / "fixtures/jra_cache_marker_contract.json").read_text())
PATH = "/dev/shm/agent-jobs/cache"


@pytest.mark.parametrize("case", CONTRACT)
def test_jra_wire_contract(case):
    if "error" in case:
        with pytest.raises(ValueError):
            parse_cache_marker(case["text"])
    else:
        marker = parse_cache_marker(case["text"])
        assert marker.owner == case["owner"]
        assert marker.release_requested is case["release_requested"]


def setup_cache(tmp_path, *, age=60, release=True, owner_active=False, path=PATH):
    settings = make_settings(tmp_path)
    fs = FakeFs(root_free=20 * GIB)
    fs.add(path, 100, age)
    fs.records[f"{path}/.agent-cache"] = "owner=lane-a\n" + ("release=requested\n" if release else "")
    ledger = FakeLedger()
    procs = FakeProcs(alive={77})
    if owner_active:
        ledger.job_rows.append({"event": "start", "id": "job", "who": "lane-a", "pid": 77, "where": "/unrelated"})
    ports = Ports(fs=fs, procs=procs, docker=FakeDocker(), clock=FakeClock(), jobs=FakeJobs(ledger), evidence=FakeEvidence(), contents=FakeContents(), custody=FakeCustody())
    return settings, ports, ledger


@pytest.mark.parametrize(("release", "age", "active", "eligible"), [
    (True, 60, False, True), (True, 60, True, False), (True, 25 * HOUR, True, False),
    (False, 24 * HOUR - 1, False, False), (False, 24 * HOUR, False, True),
    (False, 25 * HOUR, False, True), (False, 25 * HOUR, True, False),
])
def test_cache_release_age_and_owner_contract(tmp_path, release, age, active, eligible):
    settings, ports, ledger = setup_cache(tmp_path, release=release, age=age, owner_active=active)
    plan = Planner(settings, ports).build_shm()
    assert bool(plan.candidates) is eligible
    if eligible:
        result = Applier(settings, ports, ledger, FakePublisher()).apply(plan, "cache", 99)
        assert result.entries[0].outcome is Outcome.DELETED
        assert ports.fs.removed == [PATH]


@pytest.mark.parametrize("release", [False, True])
def test_cache_marker_cannot_override_existing_live_pid_guard(tmp_path, release):
    path = "/dev/shm/agent-jobs/20261228T120000Z-77"
    settings, ports, ledger = setup_cache(tmp_path, path=path, age=25 * HOUR, release=release)
    assert not ledger.job_rows
    assert not ports.procs.open
    plan = Planner(settings, ports).build_shm()
    assert not plan.candidates
    assert any(s.path == path and s.reason == "job pid 77 is alive" for s in plan.skipped)
    assert not ports.fs.removed


@pytest.mark.parametrize("guard", ["open", "mount", "source", "unknown-source", "quarantine", "malformed"])
def test_release_preserves_existing_guards(tmp_path, guard):
    path = "/dev/shm/agent-jobs/.alc-tomb-cache" if guard == "quarantine" else PATH
    settings, ports, _ = setup_cache(tmp_path, path=path)
    if guard == "open":
        ports.procs.open.add(path)
    elif guard == "mount":
        ports.docker.mounts.add(path)
    elif guard == "source":
        ports.custody.work[path] = "unpublished source"
    elif guard == "unknown-source":
        ports.custody.unknown.add(path)
    elif guard == "malformed":
        ports.fs.records[f"{path}/.agent-cache"] = "release=requested"
    assert not Planner(settings, ports).build_shm().candidates
    assert not ports.fs.removed


@pytest.mark.parametrize("change", ["release-revoked", "owner-changed", "owner-active", "marker-removed", "open", "source"])
def test_apply_revalidates_cache_contract(tmp_path, change):
    settings, ports, ledger = setup_cache(tmp_path)
    plan = Planner(settings, ports).build_shm()
    assert len(plan.candidates) == 1
    if change == "release-revoked":
        ports.fs.records[f"{PATH}/.agent-cache"] = "owner=lane-a"
    elif change == "owner-changed":
        ports.fs.records[f"{PATH}/.agent-cache"] = "owner=lane-b\nrelease=requested"
    elif change == "owner-active":
        ledger.job_rows.append({"event": "start", "id": "new", "who": "lane-a", "pid": 77, "where": "/elsewhere"})
    elif change == "marker-removed":
        del ports.fs.records[f"{PATH}/.agent-cache"]
    elif change == "open":
        ports.procs.open.add(PATH)
    elif change == "source":
        ports.custody.work[PATH] = "new unpublished source"
    result = Applier(settings, ports, ledger, FakePublisher()).apply(plan, "changed", 99)
    assert result.entries[0].outcome is not Outcome.DELETED
    assert result.entries[0].freed_bytes == 0
    assert not ports.fs.removed


@pytest.mark.parametrize("shape", ["symlink", "directory", "too-large", "invalid-utf8", "fifo"])
def test_local_marker_reader_fails_closed(tmp_path, shape):
    marker = tmp_path / ".agent-cache"
    if shape == "symlink":
        marker.symlink_to(tmp_path / "absent")
    elif shape == "directory":
        marker.mkdir()
    elif shape == "too-large":
        marker.write_text("owner=lane-a\n" + "x" * 4096)
    elif shape == "invalid-utf8":
        marker.write_bytes(b"owner=\xff")
    else:
        os.mkfifo(marker)
    with pytest.raises(IncompleteTreeError):
        read_cache_marker(LocalFileSystem(PROTECTED), str(tmp_path))


@pytest.mark.parametrize("release", [False, True])
@pytest.mark.parametrize("guard", ["none", "active", "quarantine", "source", "open", "changed", "owner-started"])
def test_stray_cache_planning_and_apply_agree(tmp_path, release, guard):
    path = "/dev/shm/.alc-tomb-cache" if guard == "quarantine" else "/dev/shm/cache-work"
    settings, ports, ledger = setup_cache(
        tmp_path, path=path, age=49 * HOUR, release=release, owner_active=guard == "active",
    )
    if guard == "source":
        ports.custody.work[path] = "unpublished source"
    if guard == "open":
        ports.procs.open.add(path)
    plan = Planner(settings, ports).build_shm()
    if guard in {"active", "quarantine", "source", "open"}:
        assert not plan.candidates
    else:
        assert len(plan.candidates) == 1
        assert plan.candidates[0].cache_marker.owner == "lane-a"
        if guard == "changed":
            ports.fs.records[f"{path}/.agent-cache"] = "owner=lane-b"
        if guard == "owner-started":
            ledger.job_rows.append({"event": "start", "id": "new", "who": "lane-a", "pid": 77, "where": "/elsewhere"})
        result = Applier(settings, ports, ledger, FakePublisher()).apply(plan, "stray", 99)
        expected = Outcome.SKIPPED_UNSAFE if guard in {"changed", "owner-started"} else Outcome.DELETED
        assert result.entries[0].outcome is expected
    assert ports.fs.removed == ([path] if guard == "none" else [])


@pytest.mark.parametrize("release", [False, True])
@pytest.mark.parametrize("age", [60, 48 * HOUR - 1, 48 * HOUR])
def test_stray_cache_release_preserves_stray_idle_window(tmp_path, release, age):
    settings, ports, _ = setup_cache(tmp_path, path="/dev/shm/cache-work", age=age, release=release)
    plan = Planner(settings, ports).build_shm()
    assert bool(plan.candidates) is (age >= 48 * HOUR)
