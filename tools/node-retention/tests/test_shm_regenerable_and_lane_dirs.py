"""Tmpfs reclaim gaps found on 2026-12-22 (swap held 4.8 GB of cold tmpfs pages and the CI gate refused jobs).

1. A tree kept for source custody (bare repository, unpushed refs) kept its regenerable subtrees too (`.venv`,
   `node_modules`, pytest basetemps): those are reclaimed on their own while the custody data and evidence stay.
2. Top-level `/dev/shm/<lane>-*` directories of finished lanes waited the 48 h stray window like any unknown directory.

Decision record: docs/adr/node_disk_retention_adr.md, "Regenerable subtrees and finished-lane directories (0.16.0)".
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from node_retention.adapters.git_custody import GitCustody
from node_retention.adapters.local import LocalFileSystem
from node_retention.application.applying import Applier
from node_retention.application.planning import Planner, Ports
from node_retention.domain.models import Outcome
from node_retention.domain.rules import stray_name_pid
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
MB = 1024**2
BARE = "bare Git repository '/x/dep.git': its refs may be the only copy"


def _row(event: str, job_id: str, who: str, pid: int = 500) -> dict[str, object]:
    return {"event": event, "id": job_id, "who": who, "pid": pid, "class": "cpu-heavy", "what": "x", "where": "/h"}


def _ports(fs: FakeFs, custody: FakeCustody, rows=None, procs=None) -> Ports:
    return Ports(
        fs=fs,
        procs=procs or FakeProcs(),
        docker=FakeDocker(),
        clock=FakeClock(),
        jobs=FakeJobs(FakeLedger(rows or [])),
        evidence=FakeEvidence(), contents=FakeContents(), custody=custody,
    )


def _plan(tmp_path: Path, fs: FakeFs, custody: FakeCustody, rows=None, procs=None, **kw: object):
    settings = make_settings(tmp_path, **kw)
    ports = _ports(fs, custody, rows, procs)
    return settings, ports, Planner(settings, ports).build_shm()


def _paths(plan) -> set[str]:
    return {c.path for c in plan.candidates}


def _reasons(plan) -> dict[str, str]:
    return {s.path: s.reason for s in plan.skipped}


FINISHED = [_row("start", "a", "fix1"), _row("end", "a", "fix1")]


def _guarded_tree(fs: FakeFs, tree: str, age: float = 3 * HOUR) -> None:
    fs.add(tree, 900 * MB, age)
    fs.add(f"{tree}/dep.git", 5 * MB, age)
    fs.add(f"{tree}/backend/.venv", 500 * MB, age)
    fs.add(f"{tree}/backend/web/node_modules", 300 * MB, age)
    fs.add(f"{tree}/evidence.json", MB, age)


# -- regenerable subtrees inside custody-guarded trees ----------------------------------------------------------


def test_regenerable_subtrees_of_a_custody_kept_tree_are_candidates_and_the_tree_is_not(tmp_path: Path) -> None:
    fs = FakeFs(root_free=20 * GIB)
    tree = f"{ROOT}/fix1-g1"
    _guarded_tree(fs, tree)
    _, _, plan = _plan(tmp_path, fs, FakeCustody(work={tree: BARE}), FINISHED)
    assert _paths(plan) == {f"{tree}/backend/.venv", f"{tree}/backend/web/node_modules"}
    assert all("kept for source custody" in c.reason for c in plan.candidates)
    assert tree in _reasons(plan) and "bare Git repository" in _reasons(plan)[tree]


def test_applying_removes_only_the_regenerable_subtrees_and_keeps_custody_and_evidence(tmp_path: Path) -> None:
    fs = FakeFs(root_free=20 * GIB)
    tree = f"{ROOT}/fix1-g1"
    _guarded_tree(fs, tree)
    settings, ports, plan = _plan(tmp_path, fs, FakeCustody(work={tree: BARE}), FINISHED)
    manifest = Applier(settings, ports, FakeLedger(), FakePublisher()).apply(plan, "r1", 1, what="t")
    assert {e.outcome for e in manifest.entries} == {Outcome.DELETED}
    assert sorted(fs.removed) == [f"{tree}/backend/.venv", f"{tree}/backend/web/node_modules"]
    assert fs.exists(f"{tree}/dep.git") and fs.exists(f"{tree}/evidence.json")


def test_the_cap_does_not_reclaim_inside_a_tree_of_a_running_lane(tmp_path: Path) -> None:
    # Review finding: the cap pass reaches trees whose lane still runs; it may take them whole, never their parts.
    fs = FakeFs(root_free=20 * GIB)
    tree = f"{ROOT}/busy-g1"
    fs.add(tree, 10 * GIB, 100 * 60.0)
    fs.add(f"{tree}/dep.git", MB, 100 * 60.0)
    fs.add(f"{tree}/.venv", 600 * MB, 100 * 60.0)
    rows = [_row("start", "b", "busy", pid=7)]
    _, _, plan = _plan(tmp_path, fs, FakeCustody(work={tree: BARE}), rows, FakeProcs(alive={7}))
    assert plan.candidates == []


@pytest.mark.parametrize("name", ["", "*", "**", "a/b", ".git"])
def test_regenerable_names_must_be_specific(tmp_path: Path, name: str) -> None:
    with pytest.raises(ValueError, match="shm_regenerable_names"):
        make_settings(tmp_path, shm_regenerable_names=[name])


def test_a_subtree_that_holds_unpreserved_git_work_of_its_own_is_kept(tmp_path: Path) -> None:
    fs = FakeFs(root_free=20 * GIB)
    tree = f"{ROOT}/fix1-g1"
    _guarded_tree(fs, tree)
    custody = FakeCustody(work={tree: BARE, f"{tree}/backend/.venv": "Git work tree has uncommitted changes"})
    _, _, plan = _plan(tmp_path, fs, custody, FINISHED)
    assert _paths(plan) == {f"{tree}/backend/web/node_modules"}


def test_unknown_custody_of_the_tree_reclaims_nothing_inside_it(tmp_path: Path) -> None:
    fs = FakeFs(root_free=20 * GIB)
    tree = f"{ROOT}/fix1-g1"
    _guarded_tree(fs, tree)
    _, _, plan = _plan(tmp_path, fs, FakeCustody(unknown={tree}), FINISHED)
    assert plan.candidates == []


def test_a_tree_of_a_running_lane_or_a_recent_tree_reclaims_nothing_inside_it(tmp_path: Path) -> None:
    fs = FakeFs(root_free=20 * GIB)
    busy, fresh = f"{ROOT}/busy-g1", f"{ROOT}/fix1-g2"
    _guarded_tree(fs, busy)
    _guarded_tree(fs, fresh, age=30 * 60.0)
    rows = [_row("start", "b", "busy", pid=7), *FINISHED]
    _, _, plan = _plan(tmp_path, fs, FakeCustody(work={busy: BARE, fresh: BARE}), rows, FakeProcs(alive={7}))
    assert plan.candidates == []


def test_a_tree_with_a_process_inside_it_reclaims_nothing(tmp_path: Path) -> None:
    fs = FakeFs(root_free=20 * GIB)
    tree = f"{ROOT}/fix1-g1"
    _guarded_tree(fs, tree)
    procs = FakeProcs(open_paths={f"{tree}/backend/.venv/bin/python"})
    _, _, plan = _plan(tmp_path, fs, FakeCustody(work={tree: BARE}), FINISHED, procs)
    assert plan.candidates == []


def test_small_regenerable_subtrees_and_unlisted_names_are_left(tmp_path: Path) -> None:
    fs = FakeFs(root_free=20 * GIB)
    tree = f"{ROOT}/fix1-g1"
    fs.add(tree, 50 * MB, 3 * HOUR)
    fs.add(f"{tree}/.venv", 2 * MB, 3 * HOUR)  # under shm_regenerable_min_mib
    fs.add(f"{tree}/data", 40 * MB, 3 * HOUR)  # not a regenerable name
    _, _, plan = _plan(tmp_path, fs, FakeCustody(work={tree: BARE}), FINISHED)
    assert plan.candidates == []


def test_regenerable_names_come_from_the_settings_and_empty_disables_the_rule(tmp_path: Path) -> None:
    fs = FakeFs(root_free=20 * GIB)
    tree = f"{ROOT}/fix1-g1"
    _guarded_tree(fs, tree)
    fs.add(f"{tree}/tb", 700 * MB, 3 * HOUR)
    custody = FakeCustody(work={tree: BARE})
    _, _, plan = _plan(tmp_path, fs, custody, FINISHED, shm_regenerable_names=["tb"])
    assert _paths(plan) == {f"{tree}/tb"}
    _, _, off = _plan(tmp_path, fs, custody, FINISHED, shm_regenerable_names=[])
    assert off.candidates == []


def test_a_custody_kept_stray_directory_reclaims_its_regenerable_subtrees_too(tmp_path: Path) -> None:
    fs = FakeFs(root_free=20 * GIB)
    tree = "/dev/shm/pc-full-1"
    _guarded_tree(fs, tree, age=63 * HOUR)
    _, _, plan = _plan(tmp_path, fs, FakeCustody(work={tree: BARE}))
    assert _paths(plan) == {f"{tree}/backend/.venv", f"{tree}/backend/web/node_modules"}


# -- finished-lane and dead-pid directories directly under /dev/shm ---------------------------------------------


def test_top_level_directory_of_a_finished_lane_goes_after_the_lane_idle_window(tmp_path: Path) -> None:
    fs = FakeFs(root_free=20 * GIB)
    fs.add("/dev/shm/fix1-run7", GIB, 3 * HOUR)
    fs.add("/dev/shm/fix1-recent", GIB, 30 * 60.0)
    fs.add("/dev/shm/unknown-run", GIB, 3 * HOUR)
    _, _, plan = _plan(tmp_path, fs, FakeCustody(), FINISHED)
    assert _paths(plan) == {"/dev/shm/fix1-run7"}
    assert "lane fix1 has no job running" in plan.candidates[0].reason


def test_top_level_directory_of_a_lane_with_a_running_job_keeps_the_stray_window(tmp_path: Path) -> None:
    fs = FakeFs(root_free=20 * GIB)
    fs.add("/dev/shm/busy-run", GIB, 3 * HOUR)
    fs.add("/dev/shm/busy-old", GIB, 60 * HOUR)
    rows = [_row("start", "b", "busy", pid=7)]
    _, _, plan = _plan(tmp_path, fs, FakeCustody(), rows, FakeProcs(alive={7}))
    assert _paths(plan) == {"/dev/shm/busy-old"}


def test_top_level_directory_naming_a_dead_pid_goes_after_the_dead_window(tmp_path: Path) -> None:
    fs = FakeFs(root_free=20 * GIB)
    fs.add("/dev/shm/pc108-2339095-t2", GIB, 3 * HOUR)
    fs.add("/dev/shm/pc108-2339096-t2", GIB, 3 * HOUR)
    _, _, plan = _plan(tmp_path, fs, FakeCustody(), None, FakeProcs(alive={2339096}))
    assert _paths(plan) == {"/dev/shm/pc108-2339095-t2"}
    assert "pid 2339095" in plan.candidates[0].reason


def test_a_finished_lane_directory_with_unpreserved_work_is_kept_under_the_same_custody_rules(tmp_path: Path) -> None:
    fs = FakeFs(root_free=20 * GIB)
    fs.add("/dev/shm/fix1-run7", GIB, 3 * HOUR)
    custody = FakeCustody(work={"/dev/shm/fix1-run7": BARE})
    _, _, plan = _plan(tmp_path, fs, custody, FINISHED)
    assert plan.candidates == []
    assert "bare Git repository" in _reasons(plan)["/dev/shm/fix1-run7"]


@pytest.mark.parametrize(
    ("name", "pid"),
    [
        ("pc108-2339095-t2", 2339095),
        ("run-12345", 12345),
        ("pc-full-20261220T000000Z", None),
        ("build-20261220", None),
        ("pr451-wip", None),
        ("x-9999999-y", None),
        ("export-2026-12345-x", None),  # the pid must directly follow the label
        ("12345-run", None),
    ],
)
def test_pid_in_a_directory_name(name: str, pid: int | None) -> None:
    assert stray_name_pid(name) == pid


# -- the real adapters -------------------------------------------------------------------------------------------


def test_local_find_dirs_returns_outermost_matches_and_never_enters_git_or_links(tmp_path: Path) -> None:
    (tmp_path / "a" / ".venv" / "lib" / "node_modules").mkdir(parents=True)
    (tmp_path / "a" / "web" / "node_modules" / "pkg").mkdir(parents=True)
    (tmp_path / "a" / ".git" / "node_modules").mkdir(parents=True)
    (tmp_path / "deep" / "1" / "2" / "3" / "4" / "node_modules").mkdir(parents=True)
    (tmp_path / "pytest-of-user" / "pytest-0").mkdir(parents=True)
    try:
        (tmp_path / "link").symlink_to(tmp_path / "a" / "web", target_is_directory=True)
        (tmp_path / "b").mkdir()
        (tmp_path / "b" / "node_modules").symlink_to(tmp_path / "a", target_is_directory=True)
    except OSError:
        pytest.skip("symlinks are not permitted on this host")
    found = LocalFileSystem(PROTECTED).find_dirs(str(tmp_path), [".venv", "node_modules", "pytest-of-*"], 3)
    assert found == [
        str(tmp_path / "a" / ".venv"),
        str(tmp_path / "a" / "web" / "node_modules"),
        str(tmp_path / "pytest-of-user"),
    ]
    assert LocalFileSystem(PROTECTED).find_dirs(str(tmp_path / "absent"), ["node_modules"], 3) == []


def test_local_find_dirs_does_not_enter_another_filesystem(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "mounted" / "node_modules").mkdir(parents=True)
    (tmp_path / "plain" / "node_modules").mkdir(parents=True)
    real_lstat = os.lstat

    class OtherDevice:
        def __init__(self, st: os.stat_result) -> None:
            self._st = st
            self.st_dev = st.st_dev + 1

        def __getattr__(self, name: str) -> object:
            return getattr(self._st, name)

    def lstat(path, *args, **kwargs):
        st = real_lstat(path, *args, **kwargs)
        return OtherDevice(st) if os.fspath(path).endswith("mounted") else st

    monkeypatch.setattr("node_retention.adapters.local.os.lstat", lstat)
    found = LocalFileSystem(PROTECTED).find_dirs(str(tmp_path), ["node_modules"], 3)
    assert found == [str(tmp_path / "plain" / "node_modules")]


needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")


@needs_git
def test_real_custody_keeps_the_bare_repository_and_frees_the_venv(tmp_path: Path) -> None:
    tree = tmp_path / "job"
    (tree / "backend" / ".venv" / "lib").mkdir(parents=True)
    (tree / "backend" / ".venv" / "lib" / "big.bin").write_bytes(b"x" * 1024)
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")} | {
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    subprocess.run(["git", "init", "--bare", "-q", str(tree / "dep.git")], check=True, capture_output=True, env=env)
    custody = GitCustody()
    assert "bare Git repository" in str(custody.unpreserved_work(str(tree)))
    assert custody.unpreserved_work(str(tree / "backend" / ".venv")) is None
