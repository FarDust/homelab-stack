"""The collector's own reads must not reset a tree's idle clock.

Regression for docs/adr/node_disk_retention_adr.md, "Idle time ignores the collector's own reads": the source custody
check hashed every tracked file and ran git (which reads `.git` and every `.gitignore`); under `relatime` that
refreshed atimes, so every later run saw the tree as "used 0.0 h ago" and the 24 h and 48 h rules never fired.
"""

from __future__ import annotations

import errno
import os
import shutil
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from node_retention.adapters import git_custody
from node_retention.adapters.git_custody import GitCustody
from node_retention.adapters.local import LocalFileSystem
from node_retention.application.planning import Planner, Ports
from node_retention.application.skip_summary import reason_class, summarize
from node_retention.domain.models import Skipped
from tests.fakes import (
    PROTECTED,
    FakeContents,
    FakeDocker,
    FakeEvidence,
    FakeJobs,
    FakeLedger,
    FakeProcs,
    make_settings,
)
from tests.test_shm_custody import _git

linux_only = pytest.mark.skipif(sys.platform != "linux", reason="atime and O_NOATIME semantics are Linux")
needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
HOUR = 3600.0
OLD = 30 * HOUR  # past the 24 h ceiling for job trees


class WallClock:
    def now(self) -> float:
        return time.time()


def _reads_refresh_atime(directory: Path) -> bool:
    probe = directory / ".atime-probe"
    probe.write_bytes(b"x")
    past = time.time() - 3 * 86400
    os.utime(probe, (past - 100, past))  # atime older than mtime: relatime and strictatime both update on read
    probe.read_bytes()
    refreshed = probe.stat().st_atime > past
    probe.unlink()
    return refreshed


@pytest.fixture
def atime_dir(tmp_path: Path) -> Iterator[Path]:
    """A directory whose filesystem records reads (tmpfs `/dev/shm` when tmp_path is mounted noatime)."""
    for base in (tmp_path, Path("/dev/shm")):
        if not base.is_dir() or not os.access(base, os.W_OK):
            continue
        directory = Path(tempfile.mkdtemp(prefix="nr-self-read-", dir=base)).resolve()
        if _reads_refresh_atime(directory):
            yield directory
            shutil.rmtree(directory, ignore_errors=True)
            return
        shutil.rmtree(directory, ignore_errors=True)
    message = "no writable filesystem here records reads in atime"
    if os.environ.get("CI"):
        pytest.fail(f"{message}: the self-read regression tests cannot run, so CI would pass without them")
    pytest.skip(message)


def _age_everything(root: Path, seconds: float) -> None:
    past = time.time() - seconds
    for current, dirs, files in os.walk(root):
        for name in (*dirs, *files):
            os.utime(os.path.join(current, name), (past, past), follow_symlinks=False)
    os.utime(root, (past, past))


SERVER = "https://git.example.org/repo.git"  # the clones of these tests stand for clones of a server


def _pushed_job_tree(base: Path, name: str) -> Path:
    """A finished job's tree: a clone whose work is all on its remote, with a .gitignore and an ignored output."""
    remote = base / f"{name}-remote.git"
    _git(base, "init", "--bare", "-q", str(remote))
    seed = base / f"{name}-seed"
    seed.mkdir()
    _git(seed, "init", "-q")
    (seed / "a.txt").write_text("a\n")
    (seed / ".gitignore").write_text("out/\n")
    _git(seed, "add", "a.txt", ".gitignore")
    _git(seed, "commit", "-q", "-m", "a")
    _git(seed, "push", "-q", str(remote), "HEAD:refs/heads/main")
    tree = base / "agent-jobs" / name
    tree.mkdir(parents=True)
    _git(tree, "clone", "-q", "--branch", "main", str(remote), "src")
    _git(tree / "src", "remote", "set-url", "origin", SERVER)
    (tree / "src" / "out").mkdir()
    (tree / "src" / "out" / "build.log").write_text("ok\n")
    _age_everything(tree, OLD)
    return tree


def _tree_with_linked_worktree(base: Path) -> Path:
    """A pushed clone plus a detached linked worktree inside the same tree: the worktree's `.git` is a file."""
    tree = _pushed_job_tree(base, "lane-wt")
    _git(tree / "src", "worktree", "add", "-q", "--detach", str(tree / "wt"))
    assert (tree / "wt" / ".git").is_file()
    _age_everything(tree, OLD)
    return tree


def _tree_with_submodule(base: Path) -> Path:
    """A pushed superproject checkout whose submodule's `.git` is a file pointing into `.git/modules`."""
    sub_tree = _pushed_job_tree(base, "lane-subsrc")
    sub_remote = base / "lane-subsrc-remote.git"
    remote = base / "lane-sm-remote.git"
    _git(base, "init", "--bare", "-q", str(remote))
    seed = base / "lane-sm-seed"
    seed.mkdir()
    _git(seed, "init", "-q")
    _git(seed, "-c", "protocol.file.allow=always", "submodule", "add", "-q", "-b", "main", str(sub_remote), "sub")
    _git(seed, "commit", "-q", "-m", "sub")
    _git(seed, "push", "-q", str(remote), "HEAD:refs/heads/main")
    tree = base / "agent-jobs" / "lane-sm"
    tree.mkdir(parents=True)
    _git(
        tree,
        "-c",
        "protocol.file.allow=always",
        "clone",
        "-q",
        "--recurse-submodules",
        "--branch",
        "main",
        str(remote),
        "src",
    )
    assert (tree / "src" / "sub" / ".git").is_file()
    for repo in (tree / "src", tree / "src" / "sub"):
        _git(repo, "remote", "set-url", "origin", SERVER)
    shutil.rmtree(sub_tree)
    _age_everything(tree, OLD)
    return tree


# -- adapters ---------------------------------------------------------------------------------------------------


@linux_only
def test_stats_count_git_metadata_by_mtime_only(tmp_path: Path) -> None:
    tree = tmp_path / "t"
    (tree / "src" / ".git" / "objects").mkdir(parents=True)
    (tree / "wt").mkdir()
    for rel in ("src/a.txt", "src/.gitignore", "src/.git/index", "src/.git/objects/ab", "wt/.git"):
        (tree / rel).write_text("x")
    _age_everything(tree, OLD)
    now = time.time()
    for rel in ("src/.gitignore", "src/.git/index", "src/.git/objects/ab", "wt/.git"):
        os.utime(tree / rel, (now, now - OLD))  # read just now, written long ago
    stats = LocalFileSystem(PROTECTED).stats(str(tree))
    assert now - stats.newest_ts > OLD - 60  # reads of Git metadata are not a use

    os.utime(tree / "src" / ".git" / "index", (now, now))  # a write to the repository is
    assert now - LocalFileSystem(PROTECTED).stats(str(tree)).newest_ts < 60


@linux_only
def test_stats_still_count_a_read_of_a_work_tree_file(tmp_path: Path) -> None:
    tree = tmp_path / "t"
    (tree / "src").mkdir(parents=True)
    (tree / "src" / "a.txt").write_text("x")
    _age_everything(tree, OLD)
    os.utime(tree / "src" / "a.txt", (time.time(), time.time() - OLD))
    assert time.time() - LocalFileSystem(PROTECTED).stats(str(tree)).newest_ts < 60


@linux_only
@needs_git
def test_custody_hashes_work_tree_files_with_o_noatime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tree = _pushed_job_tree(tmp_path, "lane-a")
    flags: dict[str, int] = {}
    real_open = os.open

    def recording_open(path, mode, *args, **kwargs):
        flags[os.fsdecode(path)] = mode
        return real_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(git_custody.os, "open", recording_open)
    assert GitCustody().unpreserved_work(str(tree)) is None
    hashed = flags[str(tree / "src" / "a.txt")]
    assert hashed & os.O_NOATIME


@linux_only
def test_custody_open_falls_back_only_when_o_noatime_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "f"
    target.write_text("x")
    calls: list[int] = []
    real_open = os.open

    def refusing(errno_value: int):
        def fake_open(path, mode, *args, **kwargs):
            calls.append(mode)
            if mode & os.O_NOATIME:
                raise PermissionError(errno_value, os.strerror(errno_value), path)
            return real_open(path, mode, *args, **kwargs)

        return fake_open

    # another user's file: EPERM for O_NOATIME, then a plain open
    monkeypatch.setattr(git_custody.os, "open", refusing(errno.EPERM))
    os.close(git_custody._open_without_atime(str(target), os.O_RDONLY))
    assert [bool(m & os.O_NOATIME) for m in calls] == [True, False]

    # an unreadable file stays an error (unknown custody), not a silent retry
    calls.clear()
    monkeypatch.setattr(git_custody.os, "open", refusing(errno.EACCES))
    with pytest.raises(PermissionError):
        git_custody._open_without_atime(str(target), os.O_RDONLY)
    assert len(calls) == 1


@linux_only
@needs_git
def test_a_custody_check_leaves_the_idle_clock_where_it_was(atime_dir: Path) -> None:
    tree = _pushed_job_tree(atime_dir, "lane-a")
    fs = LocalFileSystem(PROTECTED)
    before = fs.stats(str(tree)).newest_ts
    assert GitCustody().unpreserved_work(str(tree)) is None
    assert fs.stats(str(tree)).newest_ts == pytest.approx(before, abs=1.0)


@linux_only
@needs_git
@pytest.mark.parametrize("build", [_tree_with_linked_worktree, _tree_with_submodule], ids=["worktree", "submodule"])
def test_a_gitfile_read_by_the_custody_check_leaves_the_idle_clock_where_it_was(atime_dir: Path, build) -> None:
    tree = build(atime_dir)
    fs = LocalFileSystem(PROTECTED)
    before = fs.stats(str(tree)).newest_ts
    assert time.time() - before > OLD - 60
    assert GitCustody().unpreserved_work(str(tree)) is None
    assert fs.stats(str(tree)).newest_ts == pytest.approx(before, abs=1.0)
    plan = _planner(atime_dir, _ports()).build_shm()
    assert str(tree) in [c.path for c in plan.candidates], {s.path: s.reason for s in plan.skipped}


# -- the skip rule, end to end with the real filesystem and custody adapters ------------------------------------


class InMemory(LocalFileSystem):
    """The rules under test are those for memory, wherever the temporary folder of the host lies."""

    def filesystem_type(self, path: str, mountinfo: str = "") -> str | None:
        return "tmpfs"


def _ports(procs: FakeProcs | None = None, docker: FakeDocker | None = None, rows=None) -> Ports:
    return Ports(
        fs=InMemory(PROTECTED),
        procs=procs or FakeProcs(),
        docker=docker or FakeDocker(),
        clock=WallClock(),
        jobs=FakeJobs(FakeLedger(rows or [])),
        evidence=FakeEvidence(), contents=FakeContents(), custody=GitCustody(),
    )


def _planner(base: Path, ports: Ports) -> Planner:
    settings = make_settings(base, shm_jobs_root=base / "agent-jobs", shm_stray_root="", tmp_root=base / "tmp")
    return Planner(settings, ports)


@linux_only
@needs_git
def test_an_idle_tree_stays_collectable_after_a_run_that_did_not_remove_it(atime_dir: Path) -> None:
    tree = _pushed_job_tree(atime_dir, "lane-a")
    first = _planner(atime_dir, _ports()).build_shm()  # a dry run, or a run whose apply was interrupted
    assert [c.path for c in first.candidates] == [str(tree)]
    second = _planner(atime_dir, _ports()).build_shm()
    assert [c.path for c in second.candidates] == [str(tree)], {s.path: s.reason for s in second.skipped}


def _reason(plan, path: Path) -> str:
    assert plan.candidates == []
    return {s.path: s.reason for s in plan.skipped}[str(path)]


@linux_only
@needs_git
def test_a_live_process_keeps_the_idle_tree(atime_dir: Path) -> None:
    tree = _pushed_job_tree(atime_dir, "lane-a")
    plan = _planner(atime_dir, _ports(procs=FakeProcs(open_paths={str(tree / "src" / "a.txt")}))).build_shm()
    assert _reason(plan, tree) == "open by a process"


@linux_only
@needs_git
def test_a_container_mount_keeps_the_idle_tree(atime_dir: Path) -> None:
    tree = _pushed_job_tree(atime_dir, "lane-a")
    plan = _planner(atime_dir, _ports(docker=FakeDocker(mounts={str(tree / "src")}))).build_shm()
    assert _reason(plan, tree) == "mounted into a container"


@linux_only
@needs_git
def test_a_recent_write_or_work_tree_read_keeps_the_idle_tree(atime_dir: Path) -> None:
    tree = _pushed_job_tree(atime_dir, "lane-a")
    log = tree / "src" / "out" / "build.log"
    # The host's own mount decides: 25 h where it records one read a day.
    hours = 24 if LocalFileSystem(PROTECTED).records_every_read(str(tree)) else 25
    kept = f"no ledger lane owns it; kept until the {hours} h ceiling"
    os.utime(log, (time.time(), time.time() - OLD))  # read just now
    assert _reason(_planner(atime_dir, _ports()).build_shm(), tree) == kept
    _age_everything(tree, OLD)
    log.write_text("again\n")  # written just now
    assert _reason(_planner(atime_dir, _ports()).build_shm(), tree) == kept


@linux_only
@needs_git
def test_a_running_job_ledger_row_keeps_the_idle_tree(atime_dir: Path) -> None:
    tree = _pushed_job_tree(atime_dir, "lane-a")
    row = {"event": "start", "id": "j1", "who": "lane", "pid": 4242, "class": "cpu-heavy", "what": "x"}
    row["where"] = str(tree / "src")
    plan = _planner(atime_dir, _ports(procs=FakeProcs(alive={4242}), rows=[row])).build_shm()
    assert _reason(plan, tree).startswith("a running job of the ledger uses")


@linux_only
@needs_git
def test_unpushed_work_still_keeps_the_idle_tree(atime_dir: Path) -> None:
    tree = _pushed_job_tree(atime_dir, "lane-a")
    (tree / "src" / "a.txt").write_text("local edit\n")
    _age_everything(tree, OLD)
    assert "uncommitted or untracked" in _reason(_planner(atime_dir, _ports()).build_shm(), tree)


def test_custody_unknown_is_not_hidden_by_the_summary() -> None:
    skipped = [
        Skipped(path="/dev/shm/agent-jobs/a", size_bytes=10, reason="used 0.1 h ago, gate 24 h"),
        Skipped(path="/dev/shm/agent-jobs/b", size_bytes=5, reason="used 3.5 h ago, gate 24 h"),
        Skipped(
            path="/dev/shm/x", size_bytes=1, reason="source custody unknown: git ls-files in '/dev/shm/x/r' failed"
        ),
    ]
    assert reason_class("used 3.5 h ago, gate 24 h") == "used N h ago, gate N h"
    assert reason_class('git ls-files in "/dev/shm/x y/r" failed') == "git ls-files in <path> failed"
    summary = summarize(skipped)
    assert [(g.count, g.size_bytes, g.reason, g.example) for g in summary.groups] == [
        (2, 15, "used N h ago, gate N h", "/dev/shm/agent-jobs/a"),
        (1, 1, "source custody unknown: git ls-files in <path> failed", "/dev/shm/x"),
    ]
    assert (summary.more_groups, summary.more_entries) == (0, 0)


def test_groups_past_the_limit_are_counted_not_dropped() -> None:
    skipped = [Skipped(path=f"/p/{i}", size_bytes=1, reason=f"rule {chr(97 + i)}") for i in range(12)]
    skipped.append(Skipped(path="/p/x", size_bytes=1, reason="rule a"))
    summary = summarize(skipped, limit=10)
    assert len(summary.groups) == 10 and summary.groups[0].reason == "rule a"
    assert (summary.more_groups, summary.more_entries) == (2, 2)
