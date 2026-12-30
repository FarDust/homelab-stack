"""Source custody of tmpfs job trees: Git work kept nowhere else is never collected, under any rule.

2026-12-01: tmpfs collection had been held for 13 hours because a tree could hold uncommitted source; on the CI node
the 24 h ceiling would have removed a finished lane's checkout that still had uncommitted changes. Decision record:
docs/adr/node_disk_retention_adr.md, "Tmpfs collection apart from the root hold".
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from node_retention import cli
from node_retention.adapters.git_custody import GitCustody
from node_retention.application.applying import Applier
from node_retention.application.planning import Planner, Ports
from node_retention.domain.errors import SourceCustodyUnknownError
from node_retention.domain.models import Outcome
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

ROOT = "/dev/shm/agent-jobs"
MIN = 60.0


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
        evidence=FakeEvidence(), contents=FakeContents(), custody=custody,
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


def test_without_a_custody_adapter_no_tree_is_collected(tmp_path: Path) -> None:
    fs = FakeFs(root_free=20 * GIB)
    fs.add(f"{ROOT}/lane-g1", 100, 3 * HOUR)
    ports = Ports(fs=fs, procs=FakeProcs(), docker=FakeDocker(), clock=FakeClock(), jobs=FakeJobs(FakeLedger([])))
    plan = Planner(make_settings(tmp_path), ports).build_shm()
    assert plan.candidates == []


class AtimeBumpingCustody(FakeCustody):
    """Reading `.git` under relatime refreshes atimes: the check itself makes the tree look just read."""

    def __init__(self, fs: FakeFs) -> None:
        super().__init__()
        self.fs = fs

    def unpreserved_work(self, path: str) -> str | None:
        size, mtime, _, owned = self.fs.nodes[path]
        self.fs.nodes[path] = (size, mtime, NOW, owned)
        return super().unpreserved_work(path)


def test_the_custody_checks_own_reads_do_not_block_removal(tmp_path: Path) -> None:
    fs = FakeFs(root_free=20 * GIB)
    fs.add(f"{ROOT}/orphan-old", 100, 25 * HOUR)  # only the 24 h ceiling applies
    rows = [_row("start", "a", "other"), _row("end", "a", "other")]
    settings = make_settings(tmp_path)
    ports = Ports(
        fs=fs,
        procs=FakeProcs(),
        docker=FakeDocker(),
        clock=FakeClock(),
        jobs=FakeJobs(FakeLedger(rows)),
        evidence=FakeEvidence(), contents=FakeContents(), custody=AtimeBumpingCustody(fs),
    )
    plan = Planner(settings, ports).build_shm()
    assert [c.path for c in plan.candidates] == [f"{ROOT}/orphan-old"]
    manifest = Applier(settings, ports, FakeLedger(), FakePublisher()).apply(plan, "r1", 1, what="t")
    assert [e.outcome for e in manifest.entries] == [Outcome.DELETED]


def test_apply_rechecks_custody_and_keeps_work_that_appeared_after_the_plan(tmp_path: Path) -> None:
    fs = FakeFs(root_free=20 * GIB)
    fs.add(f"{ROOT}/lane-g1", 100, 3 * HOUR)
    custody = FakeCustody()
    rows = [_row("start", "a", "lane"), _row("end", "a", "lane")]
    settings = make_settings(tmp_path)
    ports = Ports(
        fs=fs,
        procs=FakeProcs(),
        docker=FakeDocker(),
        clock=FakeClock(),
        jobs=FakeJobs(FakeLedger(rows)),
        evidence=FakeEvidence(), contents=FakeContents(), custody=custody,
    )
    plan = Planner(settings, ports).build_shm()
    custody.work[f"{ROOT}/lane-g1"] = "Git work tree has uncommitted or untracked changes"
    manifest = Applier(settings, ports, FakeLedger(), FakePublisher()).apply(plan, "r1", 1, what="t")
    assert [e.outcome for e in manifest.entries] == [Outcome.SKIPPED_UNPRESERVED_SOURCE]
    assert fs.removed == []


def test_a_write_during_the_custody_check_keeps_the_tree(tmp_path: Path) -> None:
    fs = FakeFs(root_free=20 * GIB)
    fs.add(f"{ROOT}/lane-g1", 100, 3 * HOUR)

    class Writer(FakeCustody):
        def unpreserved_work(self, path: str) -> str | None:
            size, _, atime, owned = fs.nodes[path]
            fs.nodes[path] = (size, NOW, atime, owned)
            return None

    rows = [_row("start", "a", "lane"), _row("end", "a", "lane")]
    plan = _plan(tmp_path, fs, Writer(), rows)
    assert plan.candidates == []
    assert "written during the source custody check" in {s.path: s.reason for s in plan.skipped}[f"{ROOT}/lane-g1"]


# -- GitCustody against real repositories -------------------------------------------------------------------

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        # inherited GIT_DIR, GIT_INDEX_FILE or GIT_WORK_TREE would redirect the fixture into another repository, and a
        # host setting such as core.autocrlf would rewrite the fixture content
        env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        | {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"},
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
    _git(tree / "src", "remote", "set-url", "origin", "https://git.example.org/repo.git")  # as after a real fetch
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
def test_repository_configured_commands_do_not_run(pushed_clone: Path, tmp_path: Path) -> None:
    marker = tmp_path / "fsmonitor-ran"
    hook = tmp_path / "fsmonitor.sh"
    hook.write_text(f"#!/bin/sh\ntouch {marker.as_posix()}\n")
    hook.chmod(0o755)
    _git(pushed_clone / "src", "config", "core.fsmonitor", hook.as_posix())
    GitCustody().unpreserved_work(str(pushed_clone))
    assert not marker.exists()


def test_git_runs_behind_the_capability_drop_prefix(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    (tmp_path / "job" / "src" / ".git").mkdir(parents=True)
    seen: list[list[str]] = []

    def run(argv, **kwargs):
        seen.append(argv)
        stdout = str(tmp_path / "no-git-dir").encode() if "--absolute-git-dir" in argv else b""
        return subprocess.CompletedProcess(argv, 0, stdout, b"")

    monkeypatch.setattr("node_retention.adapters.git_custody.subprocess.run", run)
    drop = ["setpriv", "--inh-caps=-all", "--ambient-caps=-all", "--"]
    assert GitCustody(drop_prefix=drop).unpreserved_work(str(tmp_path / "job")) is None
    assert seen and all(argv[: len(drop)] == drop for argv in seen)
    assert all("core.fsmonitor=false" in argv and any(a.startswith("core.hooksPath=") for a in argv) for argv in seen)


@needs_git
def test_bare_repository_is_unpreserved(tmp_path: Path) -> None:
    _git(tmp_path, "init", "--bare", "-q", str(tmp_path / "job" / "origin.git"))
    assert "bare Git repository" in str(GitCustody().unpreserved_work(str(tmp_path / "job")))


@needs_git
def test_repository_under_an_ignored_directory_is_still_checked(pushed_clone: Path) -> None:
    src = pushed_clone / "src"
    (src / ".gitignore").write_text("build/\n")
    _git(src, "add", ".gitignore")
    _git(src, "commit", "-q", "-m", "ignore")
    _git(src, "update-ref", "refs/remotes/origin/main", "HEAD")  # as after a push
    nested = src / "build" / "inner"
    nested.mkdir(parents=True)
    _git(nested, "init", "-q")
    (nested / "x.txt").write_text("x\n")
    _git(nested, "add", "x.txt")
    _git(nested, "commit", "-q", "-m", "local only")
    assert "no remote-tracking branch" in str(GitCustody().unpreserved_work(str(pushed_clone)))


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


def test_a_write_during_the_apply_time_custody_check_keeps_the_tree(tmp_path: Path) -> None:
    fs = FakeFs(root_free=20 * GIB)
    fs.add(f"{ROOT}/lane-g1", 100, 3 * HOUR)
    custody = FakeCustody()
    rows = [_row("start", "a", "lane"), _row("end", "a", "lane")]
    settings = make_settings(tmp_path)
    ports = Ports(
        fs=fs,
        procs=FakeProcs(),
        docker=FakeDocker(),
        clock=FakeClock(),
        jobs=FakeJobs(FakeLedger(rows)),
        evidence=FakeEvidence(), contents=FakeContents(), custody=custody,
    )
    plan = Planner(settings, ports).build_shm()

    def write_during_check(path: str) -> str | None:
        size, _, atime, owned = fs.nodes[path]
        fs.nodes[path] = (size, NOW, atime, owned)
        return None

    custody.unpreserved_work = write_during_check
    manifest = Applier(settings, ports, FakeLedger(), FakePublisher()).apply(plan, "r1", 1, what="t")
    assert [e.outcome for e in manifest.entries] == [Outcome.SKIPPED_RECENT]
    assert fs.removed == []


# -- repository content never runs a command and never hides a change ------------------------------------------


@needs_git
@pytest.mark.parametrize("driver", ["clean", "process"])
@pytest.mark.parametrize("content", [b"a\n", b"z\n"], ids=["only-touched", "edited-same-size"])
def test_repository_filter_drivers_never_run(pushed_clone: Path, tmp_path: Path, driver: str, content: bytes) -> None:
    src = pushed_clone / "src"
    (src / "a.txt").write_bytes(b"a\n")
    marker = tmp_path / "filter-ran"
    _git(src, "config", f"filter.x.{driver}", f"touch '{marker.as_posix()}'; cat")
    (src / ".git" / "info").mkdir(exist_ok=True)
    (src / ".git" / "info" / "attributes").write_text("a.txt filter=x\n")
    (src / "a.txt").write_bytes(content)
    os.utime(src / "a.txt", (1, 1))  # stat-dirty: a content comparison by git would run the driver
    result = GitCustody().unpreserved_work(str(pushed_clone))
    assert not marker.exists()
    if content == b"a\n":
        assert result is None
    else:
        assert "differs from the index" in str(result)


@needs_git
@pytest.mark.parametrize("flag", ["--assume-unchanged", "--skip-worktree"])
def test_an_edit_hidden_by_an_index_flag_is_unpreserved(pushed_clone: Path, flag: str) -> None:
    src = pushed_clone / "src"
    _git(src, "update-index", flag, "a.txt")
    (src / "a.txt").write_bytes(b"hidden edit\n")
    assert "differs from the index" in str(GitCustody().unpreserved_work(str(pushed_clone)))


@needs_git
def test_a_sparse_file_left_out_of_the_work_tree_is_not_a_change(pushed_clone: Path) -> None:
    src = pushed_clone / "src"
    _git(src, "update-index", "--skip-worktree", "a.txt")
    (src / "a.txt").unlink()
    assert GitCustody().unpreserved_work(str(pushed_clone)) is None


@needs_git
def test_staged_and_deleted_files_are_unpreserved(pushed_clone: Path) -> None:
    src = pushed_clone / "src"
    (src / "a.txt").unlink()
    assert "differs from the index" in str(GitCustody().unpreserved_work(str(pushed_clone)))
    _git(src, "rm", "-q", "--cached", "a.txt")
    assert "index differs from HEAD" in str(GitCustody().unpreserved_work(str(pushed_clone)))


@needs_git
def test_staged_file_on_an_unborn_branch_is_unpreserved_and_an_empty_repository_is_not(tmp_path: Path) -> None:
    repo = tmp_path / "job" / "src"
    repo.mkdir(parents=True)
    _git(repo, "init", "-q")
    assert GitCustody().unpreserved_work(str(tmp_path / "job")) is None
    (repo / "x.txt").write_bytes(b"x\n")
    _git(repo, "add", "x.txt")
    assert "index differs from HEAD" in str(GitCustody().unpreserved_work(str(tmp_path / "job")))


@needs_git
def test_repository_inside_a_dependency_directory_is_checked(pushed_clone: Path) -> None:
    src = pushed_clone / "src"
    (src / ".gitignore").write_bytes(b"node_modules/\n")
    _git(src, "add", ".gitignore")
    _git(src, "commit", "-q", "-m", "ignore")
    _git(src, "update-ref", "refs/remotes/origin/main", "HEAD")  # as after a push
    nested = src / "node_modules" / "local-package"
    nested.mkdir(parents=True)
    _git(nested, "init", "-q")
    (nested / "x.txt").write_bytes(b"x\n")
    _git(nested, "add", "x.txt")
    _git(nested, "commit", "-q", "-m", "local only")
    assert "no remote-tracking branch" in str(GitCustody().unpreserved_work(str(pushed_clone)))


@needs_git
@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs FIFOs")
def test_a_tracked_file_replaced_by_a_fifo_does_not_block(pushed_clone: Path) -> None:
    (pushed_clone / "src" / "a.txt").unlink()
    os.mkfifo(pushed_clone / "src" / "a.txt")
    assert "differs from the index" in str(GitCustody().unpreserved_work(str(pushed_clone)))


def test_an_incomplete_untracked_listing_is_unknown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "job" / "src" / ".git").mkdir(parents=True)

    def run(argv, **kwargs):
        stderr = b"warning: could not open directory 'x/': Permission denied" if "--others" in argv else b""
        return subprocess.CompletedProcess(argv, 0, b"", stderr)

    monkeypatch.setattr("node_retention.adapters.git_custody.subprocess.run", run)
    with pytest.raises(SourceCustodyUnknownError, match="incomplete"):
        GitCustody(drop_prefix=[]).unpreserved_work(str(tmp_path / "job"))


def _pushed(src: Path, message: str) -> None:
    _git(src, "commit", "-q", "-m", message)
    _git(src, "update-ref", "refs/remotes/origin/main", "HEAD")  # as after a push


@needs_git
@pytest.mark.parametrize("replacement", ["file", "missing", "empty-directory"])
def test_a_submodule_path_is_clean_only_when_nothing_replaced_it(pushed_clone: Path, replacement: str) -> None:
    src = pushed_clone / "src"
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=src, check=True, capture_output=True, text=True
    ).stdout.strip()
    _git(src, "update-index", "--add", "--cacheinfo", f"160000,{head},sub")
    _pushed(src, "gitlink")
    if replacement == "file":
        (src / "sub").write_bytes(b"only copy\n")
        assert "differs from the index" in str(GitCustody().unpreserved_work(str(pushed_clone)))
        return
    if replacement == "empty-directory":
        (src / "sub").mkdir()
    assert GitCustody().unpreserved_work(str(pushed_clone)) is None


@needs_git
def test_an_index_path_leaving_the_repository_is_unknown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "job" / "src" / ".git").mkdir(parents=True)
    record = b"H 100644 " + b"0" * 40 + b" 0\t../outside\0"

    def run(argv, **kwargs):
        stdout = b""
        if "--stage" in argv:
            stdout = record
        elif "ls-tree" in argv:
            stdout = b"100644 blob " + b"0" * 40 + b"\t../outside\0"
        return subprocess.CompletedProcess(argv, 0, stdout, b"")

    monkeypatch.setattr("node_retention.adapters.git_custody.subprocess.run", run)
    with pytest.raises(SourceCustodyUnknownError, match="leaves the repository"):
        GitCustody(drop_prefix=[]).unpreserved_work(str(tmp_path / "job"))


@needs_git
def test_a_parent_directory_swapped_for_a_link_is_a_change(pushed_clone: Path, tmp_path: Path) -> None:
    src = pushed_clone / "src"
    (src / "d").mkdir()
    (src / "d" / "f.txt").write_bytes(b"f\n")
    _git(src, "add", "d/f.txt")
    _pushed(src, "dir")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "f.txt").write_bytes(b"f\n")
    shutil.rmtree(src / "d")
    try:
        (src / "d").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks are not permitted on this host")
    assert GitCustody().unpreserved_work(str(pushed_clone)) is not None


@needs_git
@pytest.mark.parametrize("marker", ["rebase-merge", "rebase-apply", "MERGE_AUTOSTASH"])
def test_an_operation_in_progress_is_unpreserved(pushed_clone: Path, marker: str) -> None:
    (pushed_clone / "src" / ".git" / marker).mkdir()
    assert "operation in progress" in str(GitCustody().unpreserved_work(str(pushed_clone)))


@needs_git
def test_local_commits_left_only_under_git_modules_are_unpreserved(pushed_clone: Path) -> None:
    module = pushed_clone / "src" / ".git" / "modules" / "lib"
    scratch = pushed_clone.parent / "module-work"
    scratch.mkdir()
    module.parent.mkdir()
    _git(scratch, "init", "-q", f"--separate-git-dir={module}", "work")
    (scratch / "work" / "x.txt").write_bytes(b"x\n")
    _git(scratch / "work", "add", "x.txt")
    _git(scratch / "work", "commit", "-q", "-m", "local only")
    shutil.rmtree(scratch / "work")  # what `submodule deinit` leaves: the repository without its work tree
    assert "submodule repository" in str(GitCustody().unpreserved_work(str(pushed_clone)))


@needs_git
@pytest.mark.parametrize("name", ["modules", "worktrees"])
def test_a_linked_git_directory_entry_is_unknown_not_followed(pushed_clone: Path, tmp_path: Path, name: str) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        (pushed_clone / "src" / ".git" / name).symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks are not permitted on this host")
    with pytest.raises(SourceCustodyUnknownError, match="not a plain directory"):
        GitCustody().unpreserved_work(str(pushed_clone))


@needs_git
def test_the_modules_walk_is_bounded(pushed_clone: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (pushed_clone / "src" / ".git" / "modules" / "a").mkdir(parents=True)
    custody = GitCustody()
    real_walk = os.walk

    def slow_walk(top, **kwargs):
        if str(top).endswith("modules"):
            monkeypatch.setattr("node_retention.adapters.git_custody.time.monotonic", lambda: 1e12)
        return real_walk(top, **kwargs)

    monkeypatch.setattr("node_retention.adapters.git_custody.os.walk", slow_walk)
    with pytest.raises(SourceCustodyUnknownError, match="exceeded"):
        custody.unpreserved_work(str(pushed_clone))
