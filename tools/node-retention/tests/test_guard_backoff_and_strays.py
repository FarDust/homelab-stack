from __future__ import annotations

from pathlib import Path

from node_retention.application import guard_backoff
from node_retention.application.planning import Planner, Ports
from tests.fakes import (
    GIB,
    HOUR,
    NOW,
    FakeClock,
    FakeCustody,
    FakeDocker,
    FakeFs,
    FakeJobs,
    FakeLedger,
    FakeProcs,
    make_settings,
)


def test_a_run_with_nothing_to_free_holds_the_guard_back_until_time_or_a_further_drop(tmp_path: Path) -> None:
    s = make_settings(tmp_path)
    assert guard_backoff.holds_back(s, free=4 * GIB, now=NOW) is None
    guard_backoff.record(s, reclaimable=0, free_after=4 * GIB, now=NOW)
    assert guard_backoff.holds_back(s, free=4 * GIB, now=NOW + HOUR) is not None
    assert guard_backoff.holds_back(s, free=3 * GIB, now=NOW + HOUR) is None
    assert guard_backoff.holds_back(s, free=4 * GIB, now=NOW + 7 * HOUR) is None


def test_a_run_that_can_help_or_a_corrupt_record_never_holds_back(tmp_path: Path) -> None:
    s = make_settings(tmp_path)
    guard_backoff.record(s, reclaimable=0, free_after=4 * GIB, now=NOW)
    guard_backoff.record(s, reclaimable=GIB, free_after=4 * GIB, now=NOW)
    assert guard_backoff.holds_back(s, free=4 * GIB, now=NOW) is None
    s.state_dir.mkdir(parents=True, exist_ok=True)
    (s.state_dir / guard_backoff.STATE_NAME).write_text("{", encoding="utf-8")
    assert guard_backoff.holds_back(s, free=4 * GIB, now=NOW) is None


def test_stray_tmpfs_entries_are_collected_only_when_idle_owned_and_unused(tmp_path: Path) -> None:
    fs = FakeFs(root_free=20 * GIB)
    fs.add("/dev/shm/old-tests", GIB, 30 * HOUR)
    fs.add("/dev/shm/recent", GIB, 2 * HOUR)
    fs.add("/dev/shm/open", GIB, 30 * HOUR)
    fs.add("/dev/shm/of-a-job", GIB, 30 * HOUR)
    fs.add("/dev/shm/other-user", GIB, 30 * HOUR, owned=False)
    fs.add("/dev/shm/lt-1000", GIB, 30 * HOUR)
    fs.add("/dev/shm/link", GIB, 30 * HOUR)
    fs.symlinks["/dev/shm/link"] = "/home/x"
    row = {"event": "start", "id": "j", "who": "a", "pid": 500, "class": "light", "what": "x"}
    ports = Ports(
        fs=fs,
        procs=FakeProcs(open_paths={"/dev/shm/open/file"}, alive={500}),
        docker=FakeDocker(),
        clock=FakeClock(),
        jobs=FakeJobs(FakeLedger([{**row, "where": "/dev/shm/of-a-job"}])),
        custody=FakeCustody(),
    )
    plan = Planner(make_settings(tmp_path), ports).build_shm()
    assert [c.path for c in plan.candidates] == ["/dev/shm/old-tests"]
