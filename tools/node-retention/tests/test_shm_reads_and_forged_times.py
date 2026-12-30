"""A scan that reads every file, a timestamp from the future and a root-owned file no longer keep a tree for ever."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from node_retention.adapters.local import LocalFileSystem
from node_retention.application.planning import Planner, Ports
from node_retention.domain.models import Plan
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
    make_settings,
)


def plan(tmp: Path, fs: FakeFs, **settings: object) -> Plan:
    ports = Ports(
        fs=fs, procs=FakeProcs(), docker=FakeDocker(), clock=FakeClock(), jobs=FakeJobs(FakeLedger()), evidence=FakeEvidence(), contents=FakeContents(), custody=FakeCustody()
    )
    return Planner(make_settings(tmp, **settings), ports).build_shm()


def paths(p: Plan) -> list[str]:
    return [c.path for c in p.candidates]


@pytest.mark.parametrize(
    ("written_h", "read_h", "goes"), [(50, 13, True), (50, 2.4, False), (85, 2.4, True), (47, 13, False), (47, 47, False)]
)
def test_a_read_protects_an_old_stray_for_twelve_hours_only(
    tmp_path: Path, written_h: float, read_h: float, goes: bool
) -> None:
    fs = FakeFs(100 * GIB)
    fs.add("/dev/shm/pc-full-x", 1, written_h * HOUR, read_age_s=read_h * HOUR)
    assert paths(plan(tmp_path, fs)) == (["/dev/shm/pc-full-x"] if goes else [])


def test_a_mount_that_records_one_read_a_day_needs_a_full_day(tmp_path: Path) -> None:
    fs = FakeFs(100 * GIB)
    fs.strict_atime = False
    fs.add("/dev/shm/a", 1, 72 * HOUR, read_age_s=24 * HOUR)
    fs.add("/dev/shm/b", 1, 72 * HOUR, read_age_s=26 * HOUR)
    assert paths(plan(tmp_path, fs)) == ["/dev/shm/b"]


@pytest.mark.parametrize(("strict", "read_h", "goes"), [(False, 24.5, False), (False, 25.5, True), (True, 24.5, True)])
def test_a_job_tree_ceiling_covers_a_mount_that_records_one_read_a_day(
    tmp_path: Path, strict: bool, read_h: float, goes: bool
) -> None:
    fs = FakeFs(100 * GIB)
    fs.strict_atime = strict
    fs.add("/dev/shm/agent-jobs/a", 1, 35 * HOUR, read_age_s=read_h * HOUR)
    assert (paths(plan(tmp_path, fs)) == ["/dev/shm/agent-jobs/a"]) is goes


@pytest.mark.parametrize(("options", "strict"), [("rw,nosuid", True), ("rw,relatime", False), ("rw,noatime", False)])
def test_read_recording_comes_from_the_mount_that_holds_the_path(tmp_path: Path, options: str, strict: bool) -> None:
    table = tmp_path / "mountinfo"
    table.write_text(f"1 0 8:1 / / rw,relatime - ext4 x rw\n2 1 0:2 / /dev/shm {options} - tmpfs t rw\n")
    assert LocalFileSystem(PROTECTED).records_every_read("/dev/shm/x", str(table)) is strict
    assert LocalFileSystem(PROTECTED).records_every_read("/dev/shmx", str(table)) is False
    assert LocalFileSystem(PROTECTED).records_every_read("/x", str(tmp_path / "gone")) is False


@pytest.mark.parametrize(("written_h", "read_h", "goes"), [(32, 12.5, True), (32, 2, False), (23, 12.5, False)])
def test_the_same_limit_applies_to_a_job_tree_without_a_lane(
    tmp_path: Path, written_h: float, read_h: float, goes: bool
) -> None:
    fs = FakeFs(100 * GIB)
    tree = "/dev/shm/agent-jobs/jra-owned-x"
    fs.add(tree, 1, written_h * HOUR, read_age_s=read_h * HOUR)
    assert paths(plan(tmp_path, fs)) == ([tree] if goes else [])


def test_a_job_tree_kept_by_name_stays(tmp_path: Path) -> None:
    fs = FakeFs(100 * GIB)
    fs.add("/dev/shm/agent-jobs/held-1", 1, 100 * HOUR)
    result = plan(tmp_path, fs, shm_job_keep_names=["held-*"])
    assert paths(result) == [] and any("kept by name" in s.reason for s in result.skipped)


def test_a_stray_with_a_third_users_files_is_kept_and_listed(tmp_path: Path) -> None:
    fs = FakeFs(100 * GIB)
    fs.add("/dev/shm/theirs", 1, 100 * HOUR, owned=False)
    fs.add("/dev/shm/mixed", 1, 100 * HOUR)
    fs.foreign = {"/dev/shm/mixed"}
    result = plan(tmp_path, fs)
    assert paths(result) == []
    assert {s.path for s in result.skipped if "another user" in s.reason} == {"/dev/shm/theirs", "/dev/shm/mixed"}


@pytest.mark.skipif(os.name == "nt", reason="needs POSIX change time")
def test_a_time_in_the_future_counts_as_the_change_time(tmp_path: Path) -> None:
    file = tmp_path / "f"
    file.write_text("x")
    os.utime(file, (time.time() + 10**8, time.time() + 10**8))
    assert LocalFileSystem(PROTECTED).stats(str(tmp_path)).newest_ts <= time.time() + 1
