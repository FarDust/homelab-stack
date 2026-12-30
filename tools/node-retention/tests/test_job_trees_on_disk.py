"""A jobs root on a disk: the memory rules never apply; free space, age and the ledger decide."""

from __future__ import annotations

from pathlib import Path

import pytest

from node_retention.adapters.local import LocalFileSystem
from tests.fakes import GIB, HOUR, PROTECTED, FakeFs, FakeProcs
from tests.test_shm_trees import MIN, _paths, _plan, _row

JOBS = "/data/agent-jobs"
DAY = 24 * HOUR
TIB = 1024 * GIB


def _disk(free: int = 10 * GIB) -> FakeFs:
    fs = FakeFs(root_free=free)
    fs.add(f"{JOBS}/done-g1", 20 * GIB, 8 * DAY)
    fs.add(f"{JOBS}/done-g2", 20 * GIB, 100 * MIN)
    fs.add(f"{JOBS}/busy-g1", 20 * GIB, 9 * DAY)
    fs.add(f"{JOBS}/nobody", 20 * GIB, 9 * DAY)
    return fs


def _rows() -> list[dict[str, object]]:
    return [_row("start", "1", "done"), _row("end", "1", "done"), _row("start", "2", "busy", pid=7)]


def _run(tmp_path: Path, fs: FakeFs):
    return _plan(tmp_path, fs, _rows(), FakeProcs(alive={7}), shm_jobs_root=JOBS, shm_stray_root=None)[3]


def test_a_disk_with_space_loses_nothing_however_large_the_root_is(tmp_path: Path) -> None:
    """31 GiB on a disk with 854 GiB free lost job folders that were idle for ten minutes."""
    plan = _run(tmp_path, _disk(free=TIB))
    assert _paths(plan) == set()
    assert "no job tree is judged" in plan.skipped[0].reason


def test_under_the_floor_only_an_old_tree_of_a_finished_job_goes(tmp_path: Path) -> None:
    assert _paths(_run(tmp_path, _disk())) == {f"{JOBS}/done-g1"}


def test_the_cap_still_applies_in_memory_only(tmp_path: Path) -> None:
    fs = _disk(free=TIB)
    fs.filesystems[JOBS] = "tmpfs"
    assert f"{JOBS}/done-g1" in _paths(_run(tmp_path, fs))


@pytest.mark.parametrize("kind", ["ext4", "overlay"])
def test_a_disk_filesystem_is_not_taken_for_memory(tmp_path: Path, kind: str) -> None:
    fs = _disk(free=TIB)
    fs.filesystems[JOBS] = kind
    assert _paths(_run(tmp_path, fs)) == set()


def test_the_type_comes_from_the_deepest_mount(tmp_path: Path) -> None:
    table = tmp_path / "mountinfo"
    table.write_text(
        "1 0 8:1 / / rw - ext4 /dev/a rw\n2 1 0:5 / /dev/shm rw - tmpfs tmpfs rw\n3 2 8:2 / /dev/shm/jobs rw - xfs /dev/b rw\n",
        encoding="utf-8",
    )
    fs = LocalFileSystem(PROTECTED)
    if fs.resolve("/dev/shm/x") == "/dev/shm/x":  # POSIX hosts only
        assert fs.filesystem_type("/dev/shm/x", str(table)) == "tmpfs"
        assert fs.filesystem_type("/dev/shm/jobs/x", str(table)) == "xfs"
        assert fs.filesystem_type("/home", str(table)) == "ext4"
    assert fs.filesystem_type("/home", str(tmp_path / "absent")) is None
