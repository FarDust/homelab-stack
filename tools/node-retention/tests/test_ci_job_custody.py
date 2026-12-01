"""Source custody for ci-job dirs and the decision-inbox job root (docs/adr/node_disk_retention_adr.md,
"Source custody for CI job dirs")."""

from __future__ import annotations

from pathlib import Path

import pytest

from node_retention.adapters.tree_provenance import WalkTreeProvenance
from node_retention.application.applying import Applier
from node_retention.application.planning import Planner, Ports
from node_retention.domain.errors import SourceCustodyUnknownError
from node_retention.domain.models import Category, Outcome, TreeProvenance
from tests.fakes import (
    DAY,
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
    FakeProvenance,
    FakePrs,
    FakePublisher,
    make_settings,
)
from tests.test_root_floor import CI, _job, _paths

INBOX = f"{CI}/decision-inbox"
LOCK = TreeProvenance(has_repository=False, has_lockfile=True)
NONE = TreeProvenance(has_repository=False, has_lockfile=False)


def _ports(fs: FakeFs, rows, custody: FakeCustody, provenance: FakeProvenance) -> Ports:
    return Ports(
        fs=fs,
        procs=FakeProcs(),
        docker=FakeDocker(),
        clock=FakeClock(),
        jobs=FakeJobs(FakeLedger(list(rows))),
        prs=FakePrs(set()),
        custody=custody,
        provenance=provenance,
    )


def _plan(tmp_path: Path, fs: FakeFs, rows, custody=None, provenance=None, **kw: object):
    settings = make_settings(tmp_path, ci_job_roots=[Path(CI), Path(INBOX)], **kw)
    ports = _ports(fs, rows, custody or FakeCustody(), provenance or FakeProvenance())
    return settings, ports, Planner(settings, ports).build()


def test_decision_inbox_checkouts_are_judged_one_by_one_once_it_is_a_job_root(tmp_path: Path) -> None:
    fs = FakeFs(root_free=int(7 * GIB))
    fs.add(INBOX, 3 * GIB, 5 * DAY)
    fs.add(f"{INBOX}/r019", 1 * GIB, 5 * DAY)
    fs.add(f"{INBOX}/r022", 1 * GIB, 3 * HOUR)
    rows = [*_job("a", f"{INBOX}/r019/client", 5 * DAY), *_job("b", f"{INBOX}/r022", 3 * HOUR)]
    _, _, plan = _plan(tmp_path, fs, rows)
    assert _paths(plan, Category.CI_JOB) == [f"{INBOX}/r019"]
    assert INBOX not in _paths(plan)  # the root itself is reserved, never a job dir


def test_without_the_root_the_whole_inbox_is_one_unit_that_never_ages_out(tmp_path: Path) -> None:
    fs = FakeFs(root_free=int(7 * GIB))
    fs.add(INBOX, 3 * GIB, 3 * HOUR)  # a fresh checkout keeps the directory young
    fs.add(f"{INBOX}/r019", 1 * GIB, 5 * DAY)
    settings = make_settings(tmp_path, ci_job_roots=[Path(CI)])
    ports = _ports(fs, _job("a", f"{INBOX}/r019/client", 5 * DAY), FakeCustody(), FakeProvenance())
    assert _paths(Planner(settings, ports).build(), Category.CI_JOB) == []


def test_a_tree_with_no_git_work_and_no_lock_file_is_reported_and_never_a_candidate(tmp_path: Path) -> None:
    fs = FakeFs(root_free=int(1 * GIB))
    for name in ("r020", "r021", "rel-417dc61", "r019"):
        fs.add(f"{INBOX}/{name}", 1 * GIB, 5 * DAY)
    rows = [
        *_job("a", f"{INBOX}/r020", 5 * DAY),
        *_job("b", f"{INBOX}/r021", 5 * DAY),
        *_job("c", f"{INBOX}/rel-417dc61", 5 * DAY),
        *_job("d", f"{INBOX}/r019", 5 * DAY),
    ]
    provenance = FakeProvenance(
        {f"{INBOX}/r020": NONE, f"{INBOX}/r021": NONE, f"{INBOX}/rel-417dc61": NONE, f"{INBOX}/r019": LOCK}
    )
    _, _, plan = _plan(tmp_path, fs, rows, provenance=provenance)
    assert _paths(plan, Category.CI_JOB) == [f"{INBOX}/r019"]
    notices = {n.path: n for n in plan.owner_notices}
    # once each, although the 3-day and the 1-day step both judge them
    assert len(plan.owner_notices) == 3
    assert set(notices) == {f"{INBOX}/r020", f"{INBOX}/r021", f"{INBOX}/rel-417dc61"}
    assert notices[f"{INBOX}/r020"].owner == "w" and notices[f"{INBOX}/r020"].jobs == ["a"]
    assert notices[f"{INBOX}/r020"].size_bytes == 1 * GIB
    kept = {s.path: s.reason for s in plan.skipped}
    assert "not provably reproducible" in kept[f"{INBOX}/r020"]


def test_git_work_kept_nowhere_else_or_unknown_custody_keeps_the_dir_without_a_notice(tmp_path: Path) -> None:
    fs = FakeFs(root_free=int(1 * GIB))
    names = ("dirty", "unwalkable", "no-probe", "clean")
    for name in names:
        fs.add(f"{INBOX}/{name}", 1 * GIB, 5 * DAY)
    rows = [row for n in names for row in _job(n, f"{INBOX}/{n}", 5 * DAY)]
    custody = FakeCustody(
        work={f"{INBOX}/dirty": "Git work tree has commits on no remote-tracking branch"},
        unknown={f"{INBOX}/unwalkable"},
    )
    provenance = FakeProvenance(unknown={f"{INBOX}/no-probe"})
    _, _, plan = _plan(tmp_path, fs, rows, custody=custody, provenance=provenance)
    assert _paths(plan, Category.CI_JOB) == [f"{INBOX}/clean"]
    assert plan.owner_notices == []
    kept = {s.path: s.reason for s in plan.skipped}
    assert "commits on no remote-tracking branch" in kept[f"{INBOX}/dirty"]
    assert "source custody unknown" in kept[f"{INBOX}/unwalkable"]
    assert "source custody unknown" in kept[f"{INBOX}/no-probe"]


def test_a_composition_without_a_provenance_adapter_prunes_no_job_dir(tmp_path: Path) -> None:
    fs = FakeFs(root_free=int(1 * GIB))
    fs.add(f"{CI}/old", 1 * GIB, 5 * DAY)
    settings = make_settings(tmp_path, ci_job_roots=[Path(CI)])
    ports = Ports(
        fs=fs,
        procs=FakeProcs(),
        docker=FakeDocker(),
        clock=FakeClock(),
        jobs=FakeJobs(FakeLedger(_job("a", f"{CI}/old", 5 * DAY))),
        prs=FakePrs(set()),
        custody=FakeCustody(),
    )
    plan = Planner(settings, ports).build()
    assert _paths(plan, Category.CI_JOB) == []
    assert "source custody unknown" in {s.path: s.reason for s in plan.skipped}[f"{CI}/old"]


def test_a_write_during_the_custody_check_keeps_the_dir(tmp_path: Path) -> None:
    fs = FakeFs(root_free=int(1 * GIB))
    fs.add(f"{CI}/old", 1 * GIB, 5 * DAY)

    class Writer(FakeCustody):
        def unpreserved_work(self, path: str) -> str | None:
            size, _, atime, owned = fs.nodes[path]
            fs.nodes[path] = (size, NOW, atime, owned)
            return None

    _, _, plan = _plan(tmp_path, fs, _job("a", f"{CI}/old", 5 * DAY), custody=Writer())
    assert _paths(plan, Category.CI_JOB) == []
    assert "written during the source custody check" in {s.path: s.reason for s in plan.skipped}[f"{CI}/old"]


def test_apply_rechecks_custody_and_provenance_before_removal(tmp_path: Path) -> None:
    fs = FakeFs(root_free=int(1 * GIB))
    names = ("gone-git", "gone-lock", "kept", "unknown")
    for name in names:
        fs.add(f"{CI}/{name}", 1 * GIB, 5 * DAY)
    rows = [row for n in names for row in _job(n, f"{CI}/{n}", 5 * DAY)]
    custody, provenance = FakeCustody(), FakeProvenance()
    settings, ports, plan = _plan(tmp_path, fs, rows, custody=custody, provenance=provenance)
    assert set(_paths(plan, Category.CI_JOB)) == {f"{CI}/{n}" for n in names}
    # between plan and apply: work appears, the lock file vanishes, the walk fails
    custody.work[f"{CI}/gone-git"] = "Git work tree has uncommitted or untracked changes"
    provenance.by_path[f"{CI}/gone-lock"] = NONE
    provenance.unknown.add(f"{CI}/unknown")
    manifest = Applier(settings, ports, FakeLedger(), FakePublisher()).apply(plan, "r1", 1)
    outcomes = {e.candidate.path.rsplit("/", 1)[1]: e.outcome for e in manifest.entries}
    assert outcomes == {
        "gone-git": Outcome.SKIPPED_UNPRESERVED_SOURCE,
        "gone-lock": Outcome.SKIPPED_UNREPRODUCIBLE_SOURCE,
        "kept": Outcome.DELETED,
        "unknown": Outcome.SKIPPED_UNPRESERVED_SOURCE,
    }
    assert fs.removed == [f"{CI}/kept"]


def test_owner_notices_reach_the_manifest_the_ledger_row_and_the_metrics(tmp_path: Path) -> None:
    fs = FakeFs(root_free=int(1 * GIB))
    fs.add(f"{INBOX}/r020", 2 * GIB, 5 * DAY)
    provenance = FakeProvenance({f"{INBOX}/r020": NONE})
    settings, ports, plan = _plan(tmp_path, fs, _job("a", f"{INBOX}/r020", 5 * DAY), provenance=provenance)
    ledger, publisher = FakeLedger(), FakePublisher()
    manifest = Applier(settings, ports, ledger, publisher).apply(plan, "r1", 1)
    assert [n.path for n in manifest.owner_notices] == [f"{INBOX}/r020"]
    end = next(r for r in ledger.rows if r["event"] == "end")
    assert end["owner_notice_paths"] == 1 and end["owner_notice_bytes"] == 2 * GIB
    run = publisher.files["node_retention_run.prom"]
    assert 'node_retention_owner_notice_paths{host="node-a"} 1' in run
    assert f'node_retention_owner_notice_bytes{{host="node-a"}} {2 * GIB}' in run


def test_an_empty_step_down_list_is_named_in_the_unmet_floor_reason(tmp_path: Path) -> None:
    fs = FakeFs(root_free=int(1 * GIB))
    fs.add(f"{CI}/old", 1 * GIB, 5 * DAY)
    _, _, plan = _plan(tmp_path, fs, _job("a", f"{CI}/old", 5 * DAY), floor_step_days=[])
    assert _paths(plan, Category.CI_JOB) == []
    assert "step-down is disabled (no floor_step_days entry" in plan.floor_unmet_reason


def test_the_released_defaults_keep_the_three_and_one_day_steps() -> None:
    assert make_settings(Path("/x")).floor_step_days == [3.0, 1.0]


# -- WalkTreeProvenance on a real directory ----------------------------------------------------------------


def _touch(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x")


def test_walk_finds_git_work_and_lock_files_outside_dependency_directories(tmp_path: Path) -> None:
    git_only, lock_only, nested = tmp_path / "git", tmp_path / "lock", tmp_path / "nested"
    _touch(git_only / "src" / ".git" / "HEAD")
    _touch(lock_only / "client" / "pubspec.lock")
    _touch(lock_only / "client" / "pubspec.yaml")
    _touch(nested / "a" / "b" / "uv.lock")
    _touch(nested / "a" / "b" / "pyproject.toml")
    probe = WalkTreeProvenance()
    assert probe.inspect(str(git_only)) == TreeProvenance(has_repository=True, has_lockfile=False)
    assert probe.inspect(str(lock_only)) == LOCK
    assert probe.inspect(str(nested)).has_lockfile


def test_walk_ignores_a_lock_file_or_repository_inside_dependencies(tmp_path: Path) -> None:
    tree = tmp_path / "r020"
    _touch(tree / "client" / "node_modules" / "left-pad" / "package-lock.json")
    _touch(tree / "client" / "node_modules" / "dep" / ".git" / "HEAD")
    _touch(tree / "client" / ".venv" / "lib" / "uv.lock")
    _touch(tree / "client" / "build" / "app.so")
    assert WalkTreeProvenance().inspect(str(tree)) == NONE


def test_walk_detects_a_bare_repository(tmp_path: Path) -> None:
    bare = tmp_path / "t" / "repo.git"
    _touch(bare / "HEAD")
    (bare / "objects").mkdir()
    (bare / "refs").mkdir()
    assert WalkTreeProvenance().inspect(str(tmp_path / "t")).has_repository


def test_walk_failure_is_unknown_custody(tmp_path: Path) -> None:
    with pytest.raises(SourceCustodyUnknownError):
        WalkTreeProvenance().inspect(str(tmp_path / "missing"))


def test_walk_does_not_trust_a_bare_empty_vendored_or_dangling_lock_file(tmp_path: Path) -> None:
    tree = tmp_path / "r020"
    _touch(tree / "app" / "uv.lock")  # no manifest beside it
    _touch(tree / "svc" / "go.mod")
    (tree / "svc" / "go.sum").write_text("")  # empty
    _touch(tree / "vendor" / "lib" / "Gemfile")
    _touch(tree / "vendor" / "lib" / "Gemfile.lock")  # vendored
    _touch(tree / "pkg" / "mod" / "x" / "go.mod")
    _touch(tree / "pkg" / "mod" / "x" / "go.sum")  # module cache
    link = tree / "web" / "package-lock.json"
    _touch(tree / "web" / "package.json")
    try:
        link.symlink_to(tree / "missing")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    assert WalkTreeProvenance().inspect(str(tree)) == NONE


def test_walk_does_not_count_a_git_symlink(tmp_path: Path) -> None:
    tree = tmp_path / "r021"
    (tree / "src").mkdir(parents=True)
    try:
        (tree / "src" / ".git").symlink_to(tmp_path, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    assert not WalkTreeProvenance().inspect(str(tree)).has_repository


def test_the_one_day_revisit_keeps_the_custody_reason(tmp_path: Path) -> None:
    fs = FakeFs(root_free=int(1 * GIB))
    fs.add(f"{CI}/dirty", 1 * GIB, 5 * DAY)
    custody = FakeCustody(work={f"{CI}/dirty": "Git work tree has uncommitted or untracked changes"})
    _, _, plan = _plan(tmp_path, fs, _job("a", f"{CI}/dirty", 5 * DAY), custody=custody)
    assert "uncommitted" in {s.path: s.reason for s in plan.skipped}[f"{CI}/dirty"]
    assert custody.asked.count(f"{CI}/dirty") == 1  # not walked again by the 1-day step


def test_apply_keeps_a_dir_a_job_started_on_during_the_checks(tmp_path: Path) -> None:
    fs = FakeFs(root_free=int(1 * GIB))
    fs.add(f"{CI}/busy", 1 * GIB, 5 * DAY)
    ledger = FakeLedger(list(_job("a", f"{CI}/busy", 5 * DAY)))

    class Starter(FakeProvenance):
        def inspect(self, path: str) -> TreeProvenance:
            if getattr(self, "armed", False):
                ledger.job_rows.append(
                    {"ts": "2033-05-18T03:33:20Z", "event": "start", "id": "late", "who": "w", "pid": 4242,
                     "what": "x", "where": path}
                )  # fmt: skip
            return super().inspect(path)

    provenance = Starter()
    settings = make_settings(tmp_path, ci_job_roots=[Path(CI)])
    ports = Ports(
        fs=fs,
        procs=FakeProcs(alive={4242}),
        docker=FakeDocker(),
        clock=FakeClock(),
        jobs=FakeJobs(ledger),
        prs=FakePrs(set()),
        custody=FakeCustody(),
        provenance=provenance,
    )
    plan = Planner(settings, ports).build()
    assert _paths(plan, Category.CI_JOB) == [f"{CI}/busy"]
    provenance.armed = True  # type: ignore[attr-defined]
    manifest = Applier(settings, ports, FakeLedger(), FakePublisher()).apply(plan, "r1", 1)
    assert manifest.entries[0].outcome is Outcome.SKIPPED_RUNNING_JOB and fs.removed == []
