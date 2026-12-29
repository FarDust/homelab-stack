"""Source custody for ci-job dirs and the decision-inbox job root (docs/adr/node_disk_retention_adr.md,
"Source custody for CI job dirs")."""

from __future__ import annotations

import os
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
    FakeEvidence,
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
        evidence=FakeEvidence(), custody=custody,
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
    rows = [*_job("a", f"{INBOX}/r019", 5 * DAY), *_job("b", f"{INBOX}/r022", 3 * HOUR)]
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
    _, _, plan = _plan(tmp_path, fs, rows, evidence=FakeEvidence(), custody=custody, provenance=provenance)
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
        evidence=FakeEvidence(), custody=FakeCustody(),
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

    _, _, plan = _plan(tmp_path, fs, _job("a", f"{CI}/old", 5 * DAY), evidence=FakeEvidence(), custody=Writer())
    assert _paths(plan, Category.CI_JOB) == []
    assert "written during the source custody check" in {s.path: s.reason for s in plan.skipped}[f"{CI}/old"]


def test_apply_rechecks_custody_and_provenance_before_removal(tmp_path: Path) -> None:
    fs = FakeFs(root_free=int(1 * GIB))
    names = ("gone-git", "gone-lock", "kept", "unknown")
    for name in names:
        fs.add(f"{CI}/{name}", 1 * GIB, 5 * DAY)
    rows = [row for n in names for row in _job(n, f"{CI}/{n}", 5 * DAY)]
    custody, provenance = FakeCustody(), FakeProvenance()
    settings, ports, plan = _plan(tmp_path, fs, rows, evidence=FakeEvidence(), custody=custody, provenance=provenance)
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


# -- WalkTreeProvenance on a real directory: custody at the path itself only (0.11.3) --------------------------


def _touch(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x")


def test_walk_counts_git_work_or_a_lock_pair_only_at_the_path_itself(tmp_path: Path) -> None:
    git_below, lock, nested = tmp_path / "git", tmp_path / "lock", tmp_path / "nested"
    _touch(git_below / "src" / ".git" / "HEAD")
    _touch(lock / "pubspec.lock")
    _touch(lock / "pubspec.yaml")
    _touch(nested / "a" / "b" / "uv.lock")
    _touch(nested / "a" / "b" / "pyproject.toml")
    probe = WalkTreeProvenance()
    assert probe.inspect(str(git_below)) == NONE  # a repository below is the sub-dir's custody, not this dir's
    assert probe.inspect(str(git_below / "src")) == TreeProvenance(has_repository=True, has_lockfile=False)
    assert probe.inspect(str(lock)) == LOCK
    assert probe.inspect(str(nested)) == NONE and probe.inspect(str(nested / "a" / "b")) == LOCK


def test_walk_ignores_a_lock_file_or_repository_inside_dependencies(tmp_path: Path) -> None:
    tree = tmp_path / "r020"
    _touch(tree / "client" / "node_modules" / "left-pad" / "package-lock.json")
    _touch(tree / "client" / "node_modules" / "dep" / ".git" / "HEAD")
    _touch(tree / "client" / ".venv" / "lib" / "uv.lock")
    _touch(tree / "client" / "build" / "app.so")
    assert WalkTreeProvenance().inspect(str(tree)) == NONE
    assert WalkTreeProvenance().inspect(str(tree / "client")) == NONE


def test_walk_detects_a_bare_repository_at_the_path(tmp_path: Path) -> None:
    bare = tmp_path / "t" / "repo.git"
    _touch(bare / "HEAD")
    (bare / "objects").mkdir()
    (bare / "refs").mkdir()
    assert WalkTreeProvenance().inspect(str(bare)).has_repository
    assert not WalkTreeProvenance().inspect(str(tmp_path / "t")).has_repository


def test_walk_a_missing_path_or_a_file_has_no_custody(tmp_path: Path) -> None:
    _touch(tmp_path / "build.log")
    assert WalkTreeProvenance().inspect(str(tmp_path / "missing")) == NONE
    assert WalkTreeProvenance().inspect(str(tmp_path / "build.log")) == NONE


def test_walk_failure_is_unknown_custody(tmp_path: Path) -> None:
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0)
    try:
        if os.access(locked, os.R_OK):
            pytest.skip("running with privileges that read any dir")
        with pytest.raises(SourceCustodyUnknownError):
            WalkTreeProvenance().inspect(str(locked))
    finally:
        locked.chmod(0o755)


def test_walk_does_not_trust_a_bare_empty_or_dangling_lock_file(tmp_path: Path) -> None:
    tree = tmp_path / "r020"
    _touch(tree / "app" / "uv.lock")  # no manifest beside it
    _touch(tree / "svc" / "go.mod")
    (tree / "svc" / "go.sum").write_text("")  # empty
    link = tree / "web" / "package-lock.json"
    _touch(tree / "web" / "package.json")
    try:
        link.symlink_to(tree / "missing")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    probe = WalkTreeProvenance()
    assert [probe.inspect(str(tree / d)) for d in ("app", "svc", "web")] == [NONE, NONE, NONE]


def test_walk_does_not_count_a_git_symlink_or_a_linked_dir(tmp_path: Path) -> None:
    tree = tmp_path / "r021"
    (tree / "src").mkdir(parents=True)
    _touch(tmp_path / "real" / ".git" / "HEAD")
    try:
        (tree / "src" / ".git").symlink_to(tmp_path / "real" / ".git", target_is_directory=True)
        (tree / "linked").symlink_to(tmp_path / "real", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    assert WalkTreeProvenance().inspect(str(tree / "src")) == NONE
    assert WalkTreeProvenance().inspect(str(tree / "linked")) == NONE


def test_walk_judges_a_checkout_with_custody_at_its_top_as_one_tree(tmp_path: Path) -> None:
    tree = tmp_path / "r019"
    _touch(tree / "package.json")
    _touch(tree / "package-lock.json")
    _touch(tree / "out" / "bundle.js")  # build output beside the lock file is normal
    assert WalkTreeProvenance().inspect(str(tree)).reproducible


def test_the_one_day_revisit_keeps_the_custody_reason(tmp_path: Path) -> None:
    fs = FakeFs(root_free=int(1 * GIB))
    fs.add(f"{CI}/dirty", 1 * GIB, 5 * DAY)
    custody = FakeCustody(work={f"{CI}/dirty": "Git work tree has uncommitted or untracked changes"})
    _, _, plan = _plan(tmp_path, fs, _job("a", f"{CI}/dirty", 5 * DAY), evidence=FakeEvidence(), custody=custody)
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
        evidence=FakeEvidence(), custody=FakeCustody(),
        provenance=provenance,
    )
    plan = Planner(settings, ports).build()
    assert _paths(plan, Category.CI_JOB) == [f"{CI}/busy"]
    provenance.armed = True  # type: ignore[attr-defined]
    manifest = Applier(settings, ports, FakeLedger(), FakePublisher()).apply(plan, "r1", 1)
    assert manifest.entries[0].outcome is Outcome.SKIPPED_RUNNING_JOB and fs.removed == []


# -- the allow-list (0.11.3): only exact ledger-named dirs with their own custody are candidates ----------------


def _inbox_plan(tmp_path: Path, rows, provenance=None, extra: tuple[str, ...] = (), **kw: object):
    """The inbox is NOT a configured job root: only `CI` is, so the whole inbox is one child of it. `extra` adds
    fake-filesystem nodes (relative to the inbox) for named paths that exist."""
    fs = FakeFs(root_free=int(1 * GIB))
    fs.add(INBOX, 6 * GIB, 5 * DAY)
    for name in ("r019", "r020", *extra):
        fs.add(f"{INBOX}/{name}", 1 * GIB, 5 * DAY)
    settings = make_settings(tmp_path, ci_job_roots=[Path(CI)], **kw)
    ports = _ports(fs, rows, FakeCustody(), provenance or FakeProvenance())
    return settings, ports, Planner(settings, ports).build()


class _RealWalk:
    """The production walker, reading real directories under `base` in place of the fake `CI` prefix."""

    def __init__(self, base: Path) -> None:
        self.base = str(base)

    def inspect(self, path: str) -> TreeProvenance:
        return WalkTreeProvenance().inspect(path.replace(CI, self.base, 1))


def _real_plan(tmp_path: Path, rows, extra: tuple[str, ...] = ()):
    return _inbox_plan(tmp_path, rows, provenance=_RealWalk(tmp_path), extra=extra)  # type: ignore[arg-type]


def _notice_on_inbox(plan, *named: str) -> str:
    assert INBOX not in _paths(plan)
    assert [n.path for n in plan.owner_notices] == [INBOX]
    reason = plan.owner_notices[0].reason
    for name in named:
        assert name in reason
    return reason


def _review4_inbox(tmp_path: Path) -> Path:
    """A stray lock pair at the inbox top, r019 with its own lock pair, r020 holding output only."""
    inbox = tmp_path / "decision-inbox"
    _touch(inbox / "package.json")
    _touch(inbox / "package-lock.json")
    _touch(inbox / "r019" / "package.json")
    _touch(inbox / "r019" / "package-lock.json")
    _touch(inbox / "r020" / "out" / "bundle.js")
    _touch(inbox / "r020" / "build.log")
    return inbox


R019 = [*_job("a", f"{INBOX}/r019", 5 * DAY)]


def test_review4_q1_a_row_naming_a_vanished_sub_dir_of_r020(tmp_path: Path) -> None:
    _review4_inbox(tmp_path)
    _, _, plan = _real_plan(tmp_path, [*R019, *_job("b", f"{INBOX}/r020/work", 5 * DAY)])
    assert _paths(plan, Category.CI_JOB) == [f"{INBOX}/r019"]
    _notice_on_inbox(plan, "r020/work: no longer exists")


def test_review4_q2_a_row_naming_a_file_inside_r020(tmp_path: Path) -> None:
    _review4_inbox(tmp_path)
    rows = [*R019, *_job("b", f"{INBOX}/r020/build.log", 5 * DAY)]
    _, _, plan = _real_plan(tmp_path, rows, extra=("r020/build.log",))
    assert _paths(plan, Category.CI_JOB) == [f"{INBOX}/r019"]
    _notice_on_inbox(plan, "r020/build.log: no Git work tree or lock file of its own")


def test_review4_q3_a_row_naming_r020_in_another_case(tmp_path: Path) -> None:
    _review4_inbox(tmp_path)
    _, _, plan = _real_plan(tmp_path, [*R019, *_job("b", f"{INBOX}/R020", 5 * DAY)])
    assert _paths(plan, Category.CI_JOB) == [f"{INBOX}/r019"]
    _notice_on_inbox(plan, "R020: no longer exists")


def test_review4_q4_r020_has_no_row(tmp_path: Path) -> None:
    _review4_inbox(tmp_path)
    _, _, plan = _real_plan(tmp_path, R019)
    assert _paths(plan, Category.CI_JOB) == [f"{INBOX}/r019"]
    _notice_on_inbox(plan, "no row names this dir itself")


def test_a_named_dir_with_its_own_lock_pair_is_no_candidate_when_a_named_path_below_fails(tmp_path: Path) -> None:
    """Even a row naming the inbox itself does not let its stray lock pair vouch for a named output-only r020."""
    _review4_inbox(tmp_path)
    _, _, plan = _real_plan(tmp_path, [*_job("a", INBOX, 5 * DAY), *_job("b", f"{INBOX}/r020", 5 * DAY)])
    assert _paths(plan, Category.CI_JOB) == []
    _notice_on_inbox(plan, ".: holds a named path below it that does not qualify", "r020: no Git work tree")


def test_review3_p2_a_nested_container_is_never_a_candidate(tmp_path: Path) -> None:
    inbox = tmp_path / "decision-inbox"
    _touch(inbox / "batch" / "r019" / "package.json")
    _touch(inbox / "batch" / "r019" / "package-lock.json")
    _touch(inbox / "batch" / "r020" / "out" / "bundle.js")
    _, _, plan = _real_plan(tmp_path, _job("a", f"{INBOX}/batch", 5 * DAY), extra=("batch",))
    assert _paths(plan, Category.CI_JOB) == []
    _notice_on_inbox(plan, "batch: no Git work tree or lock file of its own")


def test_review3_p3_a_stray_lock_pair_at_the_top_does_not_cover_a_job_checkout(tmp_path: Path) -> None:
    inbox = tmp_path / "decision-inbox"
    _touch(inbox / "package.json")
    _touch(inbox / "package-lock.json")
    _touch(inbox / "r020" / "out" / "bundle.js")
    _, _, plan = _real_plan(tmp_path, _job("a", f"{INBOX}/r020", 5 * DAY))
    assert _paths(plan, Category.CI_JOB) == []
    _notice_on_inbox(plan, "r020: no Git work tree")


def test_review3_p4_a_loose_artifact_beside_a_locked_checkout_stays(tmp_path: Path) -> None:
    inbox = tmp_path / "decision-inbox"
    _touch(inbox / "r019" / "package.json")
    _touch(inbox / "r019" / "package-lock.json")
    for loose in ("r020.tgz", "app.apk", "run.log"):
        _touch(inbox / loose)
    _, _, plan = _real_plan(tmp_path, R019)
    assert _paths(plan, Category.CI_JOB) == [f"{INBOX}/r019"]  # only the named, locked checkout; the files stay
    _notice_on_inbox(plan)


def test_review2_p1_one_locked_checkout_beside_an_output_only_one(tmp_path: Path) -> None:
    inbox = tmp_path / "decision-inbox"
    _touch(inbox / "r019" / "package.json")
    _touch(inbox / "r019" / "package-lock.json")
    _touch(inbox / "r020" / "out" / "bundle.js")
    _, _, plan = _real_plan(tmp_path, [*R019, *_job("b", f"{INBOX}/r020", 5 * DAY)])
    assert _paths(plan, Category.CI_JOB) == [f"{INBOX}/r019"]
    _notice_on_inbox(plan, "r020: no Git work tree")


def test_review2_rows_only_below_the_checkouts_take_nothing(tmp_path: Path) -> None:
    rows = [*_job("a", f"{INBOX}/r019/client", 5 * DAY), *_job("b", f"{INBOX}/r020/client", 5 * DAY)]
    _, _, plan = _inbox_plan(tmp_path, rows, provenance=FakeProvenance({INBOX: LOCK}))
    assert _paths(plan, Category.CI_JOB) == []
    assert len(plan.owner_notices) == 1  # once, although both steps judge it
    notice = plan.owner_notices[0]
    assert notice.path == INBOX and notice.owner == "w" and notice.jobs == ["a", "b"]
    assert "r019/client: no longer exists" in {s.path: s.reason for s in plan.skipped}[INBOX]


def test_a_dir_with_an_active_job_is_kept_without_a_notice(tmp_path: Path) -> None:
    rows = [*_job("a", f"{INBOX}/r019", 5 * DAY), *_job("b", f"{INBOX}/r020", None)]
    _, _, plan = _inbox_plan(tmp_path, rows)
    assert _paths(plan, Category.CI_JOB) == [] and plan.owner_notices == []


def test_nested_named_dirs_that_all_qualify_yield_the_outermost(tmp_path: Path) -> None:
    rows = [*_job("a", f"{INBOX}/r019", 5 * DAY), *_job("b", f"{INBOX}/r019/app", 5 * DAY)]
    _, _, plan = _inbox_plan(tmp_path, rows, extra=("r019/app",))
    assert _paths(plan, Category.CI_JOB) == [f"{INBOX}/r019"]


def test_a_named_dir_reached_through_a_link_or_kept_by_name_is_not_a_candidate(tmp_path: Path) -> None:
    rows = [*_job("a", f"{INBOX}/r019", 5 * DAY), *_job("b", f"{INBOX}/jra", 5 * DAY)]
    fs_extra = ("jra",)
    settings = make_settings(tmp_path, ci_job_roots=[Path(CI)])
    fs = FakeFs(root_free=int(1 * GIB))
    fs.add(INBOX, 6 * GIB, 5 * DAY)
    for name in ("r019", *fs_extra):
        fs.add(f"{INBOX}/{name}", 1 * GIB, 5 * DAY)
    fs.symlinks[f"{INBOX}/r019"] = "/elsewhere/r019"
    plan = Planner(settings, _ports(fs, rows, FakeCustody(), FakeProvenance())).build()
    assert _paths(plan, Category.CI_JOB) == []
    _notice_on_inbox(plan, "r019: reached through a link")


def test_a_configured_root_is_never_a_candidate(tmp_path: Path) -> None:
    fs = FakeFs(root_free=int(1 * GIB))
    fs.add(INBOX, 3 * GIB, 5 * DAY)
    rows = [*_job("a", INBOX, 5 * DAY), *_job("b", CI, 5 * DAY)]
    _, _, plan = _plan(tmp_path, fs, rows)  # INBOX and CI are both job roots here
    assert _paths(plan, Category.CI_JOB) == [] and plan.owner_notices == []


def test_apply_rechecks_the_own_custody_of_an_allow_listed_dir(tmp_path: Path) -> None:
    inbox = tmp_path / "decision-inbox"
    _touch(inbox / "r019" / "package.json")
    _touch(inbox / "r019" / "package-lock.json")
    settings, ports, plan = _real_plan(tmp_path, R019)
    assert _paths(plan, Category.CI_JOB) == [f"{INBOX}/r019"]
    (inbox / "r019" / "package-lock.json").unlink()
    manifest = Applier(settings, ports, FakeLedger(), FakePublisher()).apply(plan, "r1", 1)
    assert manifest.entries[0].outcome is Outcome.SKIPPED_UNREPRODUCIBLE_SOURCE and ports.fs.removed == []
