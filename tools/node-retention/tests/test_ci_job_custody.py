"""Source custody for ci-job dirs and the decision-inbox job root (docs/adr/node_disk_retention_adr.md,
"Source custody for CI job dirs")."""

from __future__ import annotations

from collections.abc import Collection
from pathlib import Path

import pytest

from node_retention.adapters.tree_provenance import MAX_CONTAINER_DEPTH, WalkTreeProvenance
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
        def inspect(self, path: str, job_paths: Collection[str] = ()) -> TreeProvenance:
            if getattr(self, "armed", False):
                ledger.job_rows.append(
                    {"ts": "2033-05-18T03:33:20Z", "event": "start", "id": "late", "who": "w", "pid": 4242,
                     "what": "x", "where": path}
                )  # fmt: skip
            return super().inspect(path, job_paths)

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


# -- grouping dirs: custody is per checkout (0.11.1) ---------------------------------------------------------


def _grouped_inbox_plan(tmp_path: Path, rows, provenance=None, **kw: object):
    """The inbox is NOT a configured job root: only `CI` is, so the whole inbox is one child of it."""
    fs = FakeFs(root_free=int(1 * GIB))
    fs.add(INBOX, 6 * GIB, 5 * DAY)
    fs.add(f"{INBOX}/r019", 1 * GIB, 5 * DAY)
    fs.add(f"{INBOX}/r020", 5 * GIB, 5 * DAY)
    settings = make_settings(tmp_path, ci_job_roots=[Path(CI)], **kw)
    ports = _ports(fs, rows, FakeCustody(), provenance or FakeProvenance({INBOX: LOCK}))
    return settings, ports, Planner(settings, ports).build()


def test_a_grouping_dir_with_one_custody_bearing_checkout_is_not_taken_whole(tmp_path: Path) -> None:
    rows = [*_job("a", f"{INBOX}/r019/client", 5 * DAY), *_job("b", f"{INBOX}/r020/client", 5 * DAY)]
    _, _, plan = _grouped_inbox_plan(tmp_path, rows)
    assert _paths(plan, Category.CI_JOB) == []
    assert [n.path for n in plan.owner_notices] == [INBOX]
    assert len(plan.owner_notices) == 1  # once, although both steps judge it
    assert "groups job checkouts" in {s.path: s.reason for s in plan.skipped}[INBOX]
    assert plan.owner_notices[0].owner == "w" and plan.owner_notices[0].jobs == ["a", "b"]


class _RealWalk:
    """The production walker, reading real directories under `base` in place of the fake `CI` prefix."""

    def __init__(self, base: Path) -> None:
        self.base = str(base)

    def inspect(self, path: str, job_paths: Collection[str] = ()) -> TreeProvenance:
        moved = [j.replace(CI, self.base, 1) for j in job_paths]
        return WalkTreeProvenance().inspect(path.replace(CI, self.base, 1), moved)


def test_the_review_probe_a_lock_file_in_one_checkout_does_not_vouch_for_the_inbox(tmp_path: Path) -> None:
    """Missing `decision-inbox` root, ledger rows naming each checkout, the real walk: r019 has a lock file, r020
    holds output only. The whole inbox was one reproducible candidate before 0.11.1."""
    inbox = tmp_path / "decision-inbox"
    _touch(inbox / "r019" / "package.json")
    _touch(inbox / "r019" / "package-lock.json")
    _touch(inbox / "r020" / "out" / "bundle.js")
    rows = [*_job("a", f"{INBOX}/r019", 5 * DAY), *_job("b", f"{INBOX}/r020", 5 * DAY)]
    _, _, plan = _grouped_inbox_plan(tmp_path, rows, provenance=_RealWalk(tmp_path))  # type: ignore[arg-type]
    assert _paths(plan, Category.CI_JOB) == []
    assert [n.path for n in plan.owner_notices] == [INBOX]
    assert "r020" in plan.owner_notices[0].reason


def test_a_grouping_dir_is_never_taken_whatever_its_provenance_says(tmp_path: Path) -> None:
    rows = [*_job("a", f"{INBOX}/r019/x", 5 * DAY), *_job("b", f"{INBOX}/r020/x", 5 * DAY)]
    _, _, plan = _grouped_inbox_plan(tmp_path, rows, provenance=FakeProvenance({INBOX: TreeProvenance(
        has_repository=True, has_lockfile=True)}))  # fmt: skip
    assert _paths(plan, Category.CI_JOB) == [] and len(plan.owner_notices) == 1


def test_a_grouping_dir_with_an_active_job_is_kept_without_a_notice(tmp_path: Path) -> None:
    rows = [*_job("a", f"{INBOX}/r019/client", 5 * DAY), *_job("b", f"{INBOX}/r020/client", None)]
    _, _, plan = _grouped_inbox_plan(tmp_path, rows)
    assert _paths(plan, Category.CI_JOB) == [] and plan.owner_notices == []


def test_a_row_naming_the_dir_itself_keeps_it_one_job_dir(tmp_path: Path) -> None:
    rows = [*_job("a", INBOX, 5 * DAY), *_job("b", f"{INBOX}/r020/x", 5 * DAY)]
    _, _, plan = _grouped_inbox_plan(tmp_path, rows)
    assert _paths(plan, Category.CI_JOB) == [INBOX]


def test_a_container_with_an_unproven_entry_is_kept_and_reported(tmp_path: Path) -> None:
    rows = [*_job("a", INBOX, 5 * DAY)]
    mixed = TreeProvenance(has_repository=False, has_lockfile=True, unproven_entries=("r020", "r021"))
    _, _, plan = _grouped_inbox_plan(tmp_path, rows, provenance=FakeProvenance({INBOX: mixed}))
    assert _paths(plan, Category.CI_JOB) == []
    assert [n.path for n in plan.owner_notices] == [INBOX]
    assert "r020, r021" in plan.owner_notices[0].reason


def test_apply_keeps_a_container_that_gained_an_unproven_entry(tmp_path: Path) -> None:
    rows = [*_job("a", INBOX, 5 * DAY)]
    settings, ports, plan = _grouped_inbox_plan(tmp_path, rows)
    assert _paths(plan, Category.CI_JOB) == [INBOX]
    ports.provenance.by_path[INBOX] = TreeProvenance(
        has_repository=False, has_lockfile=True, unproven_entries=("r020",)
    )
    manifest = Applier(settings, ports, FakeLedger(), FakePublisher()).apply(plan, "r1", 1)
    assert manifest.entries[0].outcome is Outcome.SKIPPED_UNREPRODUCIBLE_SOURCE


def test_walk_requires_custody_for_every_top_level_entry_of_a_container(tmp_path: Path) -> None:
    inbox = tmp_path / "decision-inbox"
    _touch(inbox / "r019" / "package.json")
    _touch(inbox / "r019" / "package-lock.json")
    _touch(inbox / "r020" / "out" / "bundle.js")
    _touch(inbox / "r021" / "node_modules" / "x" / "index.js")
    found = WalkTreeProvenance().inspect(str(inbox))
    assert found.has_lockfile and found.unproven_entries == ("r020", "r021") and not found.reproducible


def test_walk_accepts_a_container_whose_entries_all_bear_custody(tmp_path: Path) -> None:
    inbox = tmp_path / "decision-inbox"
    _touch(inbox / "r019" / "package.json")
    _touch(inbox / "r019" / "package-lock.json")
    _touch(inbox / "r020" / "app" / ".git" / "HEAD")
    (inbox / "r021" / "empty").mkdir(parents=True)  # an empty dir holds nothing to lose
    found = WalkTreeProvenance().inspect(str(inbox))
    assert found.reproducible and found.unproven_entries == ()


def test_walk_judges_a_checkout_with_custody_at_its_top_level_as_one_tree(tmp_path: Path) -> None:
    tree = tmp_path / "r019"
    _touch(tree / "package.json")
    _touch(tree / "package-lock.json")
    _touch(tree / "out" / "bundle.js")  # build output beside the lock file is normal
    found = WalkTreeProvenance().inspect(str(tree))
    assert found.reproducible and found.unproven_entries == ()


# -- one recursive rule (0.11.2): no ancestor of uncovered data is a candidate ---------------------------------


def _review3_plan(tmp_path: Path, rows):
    return _grouped_inbox_plan(tmp_path, rows, provenance=_RealWalk(tmp_path))  # type: ignore[arg-type]


def _assert_kept_with_notice(plan, *named: str) -> None:
    assert _paths(plan, Category.CI_JOB) == []
    assert [n.path for n in plan.owner_notices] == [INBOX]
    for name in named:
        assert name in plan.owner_notices[0].reason


def test_review3_p2_a_nested_container_does_not_vouch_for_an_output_only_checkout(tmp_path: Path) -> None:
    """inbox/batch/{r019 locked, r020 output only}, one ended row naming inbox/batch: a candidate in 0.11.1."""
    inbox = tmp_path / "decision-inbox"
    _touch(inbox / "batch" / "r019" / "package.json")
    _touch(inbox / "batch" / "r019" / "package-lock.json")
    _touch(inbox / "batch" / "r020" / "out" / "bundle.js")
    _, _, plan = _review3_plan(tmp_path, _job("a", f"{INBOX}/batch", 5 * DAY))
    _assert_kept_with_notice(plan, "batch/r020")


def test_review3_p3_a_stray_lock_pair_at_the_top_does_not_cover_a_job_checkout(tmp_path: Path) -> None:
    """inbox/{package.json,package-lock.json} beside inbox/r020/out, a row naming inbox/r020: loose files at a root
    never confer custody to the sibling dir the ledger names as a job checkout."""
    inbox = tmp_path / "decision-inbox"
    _touch(inbox / "package.json")
    _touch(inbox / "package-lock.json")
    _touch(inbox / "r020" / "out" / "bundle.js")
    _, _, plan = _review3_plan(tmp_path, _job("a", f"{INBOX}/r020", 5 * DAY))
    _assert_kept_with_notice(plan, "r020")


def test_review3_p4_a_loose_artifact_beside_a_locked_checkout_keeps_the_dir(tmp_path: Path) -> None:
    """inbox/r019 (lock pair) and loose r020.tgz, app.apk and run.log files, as the real fallback root holds them."""
    inbox = tmp_path / "decision-inbox"
    _touch(inbox / "r019" / "package.json")
    _touch(inbox / "r019" / "package-lock.json")
    for loose in ("r020.tgz", "app.apk", "run.log"):
        _touch(inbox / loose)
    _, _, plan = _review3_plan(tmp_path, _job("a", f"{INBOX}/r019", 5 * DAY))
    _assert_kept_with_notice(plan, "r020.tgz", "app.apk", "run.log")


def test_review3_control_a_fully_covered_inbox_is_still_a_candidate(tmp_path: Path) -> None:
    """The rule does not over-reach: nested checkouts that all bear custody, and a lock-file project whose own build
    output and logs sit beside the lock file, leave the dir a candidate."""
    inbox = tmp_path / "decision-inbox"
    _touch(inbox / "batch" / "r019" / "package.json")
    _touch(inbox / "batch" / "r019" / "package-lock.json")
    _touch(inbox / "batch" / "r019" / "out" / "bundle.js")
    _touch(inbox / "batch" / "r019" / "build.log")
    _touch(inbox / "batch" / "r020" / "app" / ".git" / "HEAD")
    _touch(inbox / "batch" / "r020" / "app" / "dist" / "x.tgz")
    rows = [*_job("a", f"{INBOX}/batch", 5 * DAY), *_job("b", f"{INBOX}/batch/r019", 5 * DAY)]
    _, _, plan = _review3_plan(tmp_path, rows)
    assert _paths(plan, Category.CI_JOB) == [INBOX] and plan.owner_notices == []
    cand = next(c for c in plan.candidates if c.path == INBOX)
    assert cand.job_paths == (f"{INBOX}/batch", f"{INBOX}/batch/r019")


def test_walk_the_rule_recurses_to_any_depth(tmp_path: Path) -> None:
    tree = tmp_path / "t"
    _touch(tree / "a" / "b" / "c" / "ok" / "Cargo.toml")
    _touch(tree / "a" / "b" / "c" / "ok" / "Cargo.lock")
    _touch(tree / "a" / "b" / "c" / "bare" / "only.bin")
    _touch(tree / "a" / "b" / "deps" / "node_modules" / "x" / "package.json")
    _touch(tree / "a" / "b" / "c" / "venv-only" / ".venv" / "lib" / "x.py")
    found = WalkTreeProvenance().inspect(str(tree))
    assert found.has_lockfile and not found.reproducible
    assert found.unproven_entries == ("a/b/c/bare", "a/b/c/venv-only", "a/b/deps")


def test_walk_a_ledger_boundary_is_judged_on_its_own_below_a_lock_file_but_not_below_git(tmp_path: Path) -> None:
    locked, git = tmp_path / "locked", tmp_path / "git"
    for top in (locked, git):
        _touch(top / "job" / "out" / "bundle.js")
    _touch(locked / "go.mod")
    _touch(locked / "go.sum")
    _touch(git / ".git" / "HEAD")
    probe = WalkTreeProvenance()

    def rows(top: Path) -> list[str]:
        return [(top / "job").as_posix(), (top / "gone").as_posix(), top.as_posix()]  # a missing path is no boundary

    assert probe.inspect(locked.as_posix(), rows(locked)).unproven_entries == ("job",)
    assert probe.inspect(locked.as_posix()).reproducible  # no row: a project's own output is covered by its lock file
    assert probe.inspect(git.as_posix(), rows(git)).reproducible  # SourceCustody checks the whole work tree


def test_walk_a_link_or_dependency_dir_at_a_container_top_is_unproven(tmp_path: Path) -> None:
    tree = tmp_path / "t"
    _touch(tree / "ok" / ".git" / "HEAD")
    _touch(tree / "node_modules" / "x" / "index.js")
    try:
        (tree / "elsewhere").symlink_to(tmp_path, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    assert WalkTreeProvenance().inspect(str(tree)).unproven_entries == ("elsewhere", "node_modules")


def test_walk_an_over_deep_container_chain_is_unknown_custody(tmp_path: Path) -> None:
    deep = tmp_path / "t"
    leaf = deep.joinpath(*["d"] * (MAX_CONTAINER_DEPTH + 2))
    try:
        _touch(leaf / "x")
    except OSError:
        pytest.skip("path too long on this platform")
    with pytest.raises(SourceCustodyUnknownError):
        WalkTreeProvenance().inspect(str(deep))


def test_apply_rejudges_with_the_planned_ledger_boundaries(tmp_path: Path) -> None:
    """Between plan and apply a stray lock pair appears at the inbox top and r020 loses its own lock file: the
    boundary the plan recorded still keeps r020 judged on its own."""
    inbox = tmp_path / "decision-inbox"
    _touch(inbox / "r020" / "package.json")
    _touch(inbox / "r020" / "package-lock.json")
    settings, ports, plan = _review3_plan(tmp_path, _job("a", f"{INBOX}/r020", 5 * DAY))
    assert _paths(plan, Category.CI_JOB) == [INBOX]
    _touch(inbox / "package.json")
    _touch(inbox / "package-lock.json")
    (inbox / "r020" / "package-lock.json").unlink()
    manifest = Applier(settings, ports, FakeLedger(), FakePublisher()).apply(plan, "r1", 1)
    assert manifest.entries[0].outcome is Outcome.SKIPPED_UNREPRODUCIBLE_SOURCE
    assert "r020" in manifest.entries[0].detail and ports.fs.removed == []
