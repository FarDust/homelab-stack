"""Source custody of tmpfs job trees: Git work kept nowhere else is never collected, under any rule.

2026-12-01: tmpfs collection had been held for 13 hours because a tree could hold uncommitted source; on the CI node
the 24 h ceiling would have removed a finished lane's checkout that still had uncommitted changes. Decision record:
docs/adr/node_disk_retention_adr.md, "Tmpfs collection apart from the root hold".
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from node_retention import cli
from node_retention.adapters.git_custody import GitCustody
from node_retention.application.planning import Planner, Ports
from node_retention.domain.errors import SourceCustodyUnknownError
from tests.fakes import GIB, HOUR, FakeClock, FakeDocker, FakeFs, FakeJobs, FakeLedger, FakeProcs, make_settings

ROOT = "/dev/shm/agent-jobs"
MIN = 60.0


class FakeCustody:
    def __init__(self, work: dict[str, str] | None = None, unknown: set[str] | None = None) -> None:
        self.work = work or {}
        self.unknown = unknown or set()
        self.asked: list[str] = []

    def unpreserved_work(self, path: str) -> str | None:
        self.asked.append(path)
        if path in self.unknown:
            raise SourceCustodyUnknownError(f"cannot walk {path}")
        return self.work.get(path)


def _row(event: str, job_id: str, who: str, pid: int = 500) -> dict[str, object]:
    return {"event": event, "id": job_id, "who": who, "pid": pid, "class": "cpu-heavy", "what": "x", "where": "/h"}


def _plan(tmp_path: Path, fs: FakeFs, custody: FakeCustody, rows=None, procs=None):
    settings = make_settings(tmp_path)
    ports = Ports(
        fs=fs,
        procs=procs or FakeProcs(),
        docker=FakeDocker(),
        clock=FakeClock(),
        jobs=FakeJobs(FakeLedger(rows or [])),
        custody=custody,
    )
    return Planner(settings, ports).build_shm()


def test_finished_lane_tree_with_unpreserved_git_work_is_kept_and_the_reason_reported(tmp_path: Path) -> None:
    fs = FakeFs(root_free=20 * GIB)
    fs.add(f"{ROOT}/pr451-wip", 40 * 1024**2, 3 * HOUR)
    fs.add(f"{ROOT}/pr451-done", 40 * 1024**2, 3 * HOUR)
    fs.add(f"{ROOT}/orphan-old", 40 * 1024**2, 25 * HOUR)  # 24 h ceiling, no ledger lane
    custody = FakeCustody(
        work={
            f"{ROOT}/pr451-wip": "Git work tree x has uncommitted or untracked changes",
            f"{ROOT}/orphan-old": "Git work tree y has commits, tags or stashes on no remote-tracking branch",
        }
    )
    plan = _plan(tmp_path, fs, custody, [_row("start", "a", "pr451"), _row("end", "a", "pr451")])
    assert {c.path for c in plan.candidates} == {f"{ROOT}/pr451-done"}
    reasons = {s.path: s.reason for s in plan.skipped}
    assert "uncommitted" in reasons[f"{ROOT}/pr451-wip"]
    assert "no remote-tracking branch" in reasons[f"{ROOT}/orphan-old"]


def test_unknown_custody_keeps_the_tree(tmp_path: Path) -> None:
    fs = FakeFs(root_free=20 * GIB)
    fs.add(f"{ROOT}/lane-g1", 100, 3 * HOUR)
    custody = FakeCustody(unknown={f"{ROOT}/lane-g1"})
    plan = _plan(tmp_path, fs, custody, [_row("start", "a", "lane"), _row("end", "a", "lane")])
    assert plan.candidates == []
    assert "source custody unknown" in {s.path: s.reason for s in plan.skipped}[f"{ROOT}/lane-g1"]


def test_cap_eviction_respects_custody(tmp_path: Path) -> None:
    fs = FakeFs(root_free=20 * GIB)
    ages = {"a": 100, "b": 90, "c": 80, "d": 70, "e": 60}
    for lane, age in ages.items():
        fs.add(f"{ROOT}/l{lane}-g1", 2 * GIB, age * MIN)
    rows = [_row("start", f"id{lane}", f"l{lane}", pid=7) for lane in ages]
    custody = FakeCustody(work={f"{ROOT}/la-g1": "Git work tree has uncommitted or untracked changes"})
    plan = _plan(tmp_path, fs, custody, rows, FakeProcs(alive={7}))
    # the oldest tree holds unpreserved work, so the next oldest goes instead
    assert {c.path for c in plan.candidates} == {f"{ROOT}/lb-g1"}


def test_custody_is_asked_only_for_trees_that_passed_every_other_rule(tmp_path: Path) -> None:
    fs = FakeFs(root_free=20 * GIB)
    fs.add(f"{ROOT}/lane-g1", 100, 30 * MIN)  # used recently: kept before custody is needed
    custody = FakeCustody()
    _plan(tmp_path, fs, custody, [_row("start", "a", "lane"), _row("end", "a", "lane")])
    assert custody.asked == []


def test_production_composition_wires_git_custody(tmp_path: Path) -> None:
    assert isinstance(cli._ports(make_settings(tmp_path)).custody, GitCustody)


# -- GitCustody against real repositories -------------------------------------------------------------------

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


@pytest.fixture
def pushed_clone(tmp_path: Path) -> Path:
    remote = tmp_path / "remote.git"
    _git(tmp_path, "init", "--bare", "-q", str(remote))
    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "-q")
    (seed / "a.txt").write_text("a\n")
    _git(seed, "add", "a.txt")
    _git(seed, "commit", "-q", "-m", "a")
    _git(seed, "push", "-q", str(remote), "HEAD:refs/heads/main")
    tree = tmp_path / "job"
    tree.mkdir()
    _git(tree, "clone", "-q", "--branch", "main", str(remote), "src")
    return tree


@needs_git
def test_clean_pushed_clone_and_plain_tree_have_no_unpreserved_work(pushed_clone: Path, tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    (plain / "node_modules" / "pkg").mkdir(parents=True)
    assert GitCustody().unpreserved_work(str(pushed_clone)) is None
    assert GitCustody().unpreserved_work(str(plain)) is None


@needs_git
def test_uncommitted_and_untracked_changes_are_unpreserved(pushed_clone: Path) -> None:
    (pushed_clone / "src" / "new.txt").write_text("wip\n")
    assert "uncommitted or untracked" in str(GitCustody().unpreserved_work(str(pushed_clone)))


@needs_git
def test_local_commit_and_stash_are_unpreserved(pushed_clone: Path) -> None:
    src = pushed_clone / "src"
    (src / "a.txt").write_text("b\n")
    _git(src, "stash", "-q")
    assert "no remote-tracking branch" in str(GitCustody().unpreserved_work(str(pushed_clone)))
    _git(src, "stash", "drop", "-q")
    (src / "a.txt").write_text("c\n")
    _git(src, "commit", "-q", "-am", "local")
    assert "no remote-tracking branch" in str(GitCustody().unpreserved_work(str(pushed_clone)))


@needs_git
def test_custody_check_does_not_write_into_the_tree(pushed_clone: Path) -> None:
    index = pushed_clone / "src" / ".git" / "index"
    before = index.stat().st_mtime_ns
    (pushed_clone / "src" / "a.txt").touch()  # stat-dirty: a locking status would rewrite the index
    GitCustody().unpreserved_work(str(pushed_clone))
    assert index.stat().st_mtime_ns == before
    assert not (pushed_clone / "src" / ".git" / "index.lock").exists()


@needs_git
def test_broken_repository_is_unknown_not_clean(tmp_path: Path) -> None:
    tree = tmp_path / "job" / "src"
    (tree / ".git").mkdir(parents=True)  # not a repository: git fails
    with pytest.raises(SourceCustodyUnknownError):
        GitCustody().unpreserved_work(str(tmp_path / "job"))


@needs_git
def test_repository_deep_inside_the_tree_is_found(pushed_clone: Path) -> None:
    deep = pushed_clone / "a" / "b" / "c" / "d" / "e" / "f" / "g"
    deep.mkdir(parents=True)
    _git(deep, "init", "-q")
    (deep / "x.txt").write_text("x\n")
    assert "uncommitted or untracked" in str(GitCustody().unpreserved_work(str(pushed_clone)))


def test_unreadable_directory_is_unknown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def walk(top, onerror=None, followlinks=False):
        onerror(PermissionError(13, "Permission denied", str(tmp_path / "root-owned")))
        return iter(())

    monkeypatch.setattr("node_retention.adapters.git_custody.os.walk", walk)
    with pytest.raises(SourceCustodyUnknownError):
        GitCustody().unpreserved_work(str(tmp_path))
