"""Build output of idle non-git job dirs, on a real filesystem (docs/adr/node_disk_retention_adr.md)."""

from __future__ import annotations

import os
import shutil
import time
from dataclasses import replace
from pathlib import Path

import pytest

from node_retention import cli
from node_retention.adapters.build_outputs import LocalBuildOutputs
from node_retention.adapters.local import LocalFileSystem
from node_retention.application.applying import Applier
from node_retention.application.planning import Planner, Ports
from node_retention.config import Settings
from node_retention.domain.models import Candidate, Category, Outcome, Plan
from tests.fakes import (
    LIST_FILE,
    PROTECTED,
    FakeContents,
    FakeCustody,
    FakeDocker,
    FakeEvidence,
    FakeJobs,
    FakeLedger,
    FakeProcs,
    FakeProvenance,
    FakePublisher,
)

MIB = 1024**2


class Clock:
    def now(self) -> float:
        return time.time()


class World:
    def __init__(self, tmp: Path, **overrides: object) -> None:
        self.base = Path(os.path.realpath(tmp))
        self.root = self.base / "jobs"
        self.root.mkdir()
        values: dict[str, object] = {
            "host": "node-a", "protected_data_file": LIST_FILE,
            "home": self.base / "home",
            "ci_root": self.base / "home" / "ci",
            "tmp_root": self.base / "tmp",
            "shm_jobs_root": self.base / "shm-jobs",
            "shm_stray_root": "",
            "state_dir": self.base / "state",
            "ledger_path": self.base / "ledger.jsonl",
            "ci_job_roots": [self.root],
            "root_free_floor_gib": 0.0,
            "build_output_min_mib": 1,
        }
        self.settings = Settings(**(values | overrides))  # type: ignore[arg-type]
        self.procs = FakeProcs()
        self.docker = FakeDocker()
        self.jobs = FakeLedger()
        self.ports = Ports(
            fs=LocalFileSystem(PROTECTED),
            procs=self.procs,
            docker=self.docker,
            clock=Clock(),
            jobs=FakeJobs(self.jobs),
            outputs=LocalBuildOutputs(PROTECTED),
        )

    def project(self, name: str = "job/client", *, lock: bool = True, age_h: float = 72) -> Path:
        project = self.root / name
        files = {
            "pubspec.yaml": 10,
            "lib/main.dart": 10,
            ".dart_tool/cache.bin": 2 * MIB,
            "build/web/main.js": 2 * MIB,
            "build/app/intermediates/classes.bin": 2 * MIB,
            "build/app/intermediates/split.apk": 100,
            "build/app/outputs/flutter-apk/app-release.apk": 100,
            "build/app/outputs/bundle/release/app-release.aab": 100,
            "build/app/outputs/mapping/release/mapping.txt": 100,
        }
        if lock:
            files["pubspec.lock"] = 10
        for relative, size in files.items():
            path = project / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(os.urandom(size))
        self.age(project, age_h)
        return project

    @staticmethod
    def age(tree: Path, hours: float) -> None:
        stamp = time.time() - hours * 3600
        for current, dirs, files in os.walk(tree, topdown=False):
            for name in (*files, *dirs):
                os.utime(os.path.join(current, name), (stamp, stamp), follow_symlinks=False)
        os.utime(tree, (stamp, stamp))

    def plan(self) -> Plan:
        return Planner(self.settings, self.ports).build()

    def outputs(self) -> list[Candidate]:
        return [c for c in self.plan().candidates if c.category is Category.BUILD_OUTPUT]

    def apply(self, plan: Plan | None = None):
        applier = Applier(self.settings, self.ports, FakeLedger(), FakePublisher())
        return applier.apply(plan or self.plan(), "run-1", os.getpid()), applier


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


def test_removes_output_keeps_artifacts_and_sources_with_a_manifest(world: World) -> None:
    project = world.project()
    plan = world.plan()
    [cand] = plan.candidates
    assert cand.path == str(project)
    assert sorted(cand.removals) == sorted(
        str(project / p) for p in (".dart_tool", "build/web", "build/app/intermediates/classes.bin")
    )
    assert project.joinpath("build/web/main.js").exists(), "planning removes nothing"

    manifest, applier = world.apply(plan)

    [entry] = manifest.entries
    assert entry.outcome is Outcome.DELETED, entry.detail
    assert entry.freed_bytes >= 6 * MIB
    assert not project.joinpath(".dart_tool").exists()
    assert not project.joinpath("build/web").exists()
    for kept in (
        "build/app/outputs/flutter-apk/app-release.apk",
        "build/app/outputs/bundle/release/app-release.aab",
        "build/app/outputs/mapping/release/mapping.txt",
        "build/app/intermediates/split.apk",
        "lib/main.dart",
        "pubspec.lock",
    ):
        assert project.joinpath(kept).exists(), kept
    written = applier.manifest_path("run-1").read_text(encoding="utf-8")
    assert str(project / "build/web") in written
    assert str(project / "build/app/outputs") in written
    assert world.outputs() == [], "a pruned project is not proposed again"


def test_output_without_artifacts_goes_whole(world: World) -> None:
    project = world.project()
    shutil.rmtree(project / "build/app/outputs")
    (project / "build/app/intermediates/split.apk").unlink()
    world.age(project, 72)
    [cand] = world.outputs()
    assert sorted(cand.removals) == [str(project / ".dart_tool"), str(project / "build")]


@pytest.mark.parametrize("marker", ["job/.git", "job/client/.git", "job/client/build/dep/.git"])
def test_git_folders_are_left_to_the_custody_rules(world: World, marker: str) -> None:
    world.project()
    (world.root / marker).mkdir(parents=True)
    world.age(world.root / "job", 72)
    assert world.outputs() == []


def test_without_lock_file_nothing_is_taken(world: World) -> None:
    world.project(lock=False)
    assert world.outputs() == []


def test_recent_write_keeps_the_project(world: World) -> None:
    world.project(age_h=47)
    assert world.outputs() == []


def test_size_threshold(tmp_path: Path) -> None:
    world = World(tmp_path, build_output_min_mib=100)
    world.project()
    plan = world.plan()
    assert plan.candidates == []
    assert any("under 100 MiB" in s.reason for s in plan.skipped)


def test_disabled(tmp_path: Path) -> None:
    world = World(tmp_path, build_output_enabled=False)
    world.project()
    assert world.outputs() == []


def test_kept_names_and_links_are_not_entered(world: World) -> None:
    world.project("tools/flutter/pkg")
    real = world.project("elsewhere/client")
    os.symlink(real.parent, world.root / "link")
    assert [c.path for c in world.outputs()] == [str(real)]


@pytest.mark.parametrize("holder", ["ledger", "open-file", "cwd-at-job", "mount-at-job"])
def test_live_jobs_are_kept(world: World, holder: str) -> None:
    project = world.project()
    job = str(project.parent)
    if holder == "ledger":
        world.jobs.job_rows = [{"id": "j1", "event": "start", "where": job}]
    elif holder == "open-file":
        world.procs.open = {str(project / "build/web/main.js")}
    elif holder == "cwd-at-job":
        world.procs.open = {job}
    else:
        world.docker.mounts = {job}
    assert world.outputs() == []


def test_a_process_at_the_root_does_not_hold_every_job(world: World) -> None:
    world.project()
    world.procs.open = {str(world.root)}
    assert len(world.outputs()) == 1


@pytest.mark.parametrize(
    ("change", "outcome"),
    [
        ("write", Outcome.SKIPPED_RECENT),
        ("open", Outcome.SKIPPED_OPEN),
        ("mount", Outcome.SKIPPED_MOUNTED),
        ("job", Outcome.SKIPPED_RUNNING_JOB),
        ("lock-gone", Outcome.SKIPPED_UNREPRODUCIBLE_SOURCE),
        ("git", Outcome.SKIPPED_UNREPRODUCIBLE_SOURCE),
    ],
)
def test_apply_rechecks_after_the_plan(world: World, change: str, outcome: Outcome) -> None:
    project = world.project()
    plan = world.plan()
    if change == "write":
        (project / "lib/main.dart").write_text("changed")
    elif change == "open":
        world.procs.open = {str(project)}
    elif change == "mount":
        world.docker.mounts = {str(project)}
    elif change == "job":
        world.jobs.job_rows = [{"id": "j1", "event": "start", "where": str(project)}]
    elif change == "lock-gone":
        (project / "pubspec.lock").unlink()
    else:
        (project / ".git").mkdir()
    manifest, _ = world.apply(plan)
    assert [e.outcome for e in manifest.entries] == [outcome]
    assert project.joinpath("build/web/main.js").exists()


def test_nested_projects_are_both_pruned(world: World) -> None:
    outer = world.project()
    inner = world.project("job/client/packages/inner")
    world.age(outer, 72)
    manifest, _ = world.apply()
    assert [e.outcome for e in manifest.entries] == [Outcome.DELETED, Outcome.DELETED]
    assert not inner.joinpath(".dart_tool").exists()


def test_removal_that_leaves_the_path_is_a_failure(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.project()
    plan = world.plan()

    def refuse(self: LocalFileSystem, path: str) -> None:
        raise PermissionError(path)

    monkeypatch.setattr(LocalFileSystem, "remove", refuse)
    manifest, _ = world.apply(plan)
    [entry] = manifest.entries
    assert entry.outcome is Outcome.FAILED
    assert entry.freed_bytes == 0
    assert world.docker.calls[0].startswith("root-rm:")


def test_production_wiring_and_logged_plan(world: World, capsys: pytest.CaptureFixture[str]) -> None:
    assert isinstance(cli._ports(world.settings).outputs, LocalBuildOutputs)
    project = world.project()
    cli._render(world.plan())
    logged = capsys.readouterr().err
    assert "build output plan:" in logged
    assert str(project / "build/web") in logged
    assert str(project / "build/app/outputs") in logged


def test_pruning_does_not_reset_folder_age(world: World) -> None:
    project = world.project()
    world.age(project.parent, 72)
    before = LocalFileSystem(PROTECTED).stats(str(project.parent)).newest_mtime
    manifest, _ = world.apply()
    assert [e.outcome for e in manifest.entries] == [Outcome.DELETED]
    assert LocalFileSystem(PROTECTED).stats(str(project.parent)).newest_mtime <= before


def test_symbols_and_other_module_outputs_stay(world: World) -> None:
    project = world.project()
    extra = ["build/debug-info/app.android-arm64.symbols", "build/obfuscation-map.json", "build/wear/outputs/log.txt"]
    for relative in extra:
        path = project / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x")
    world.age(project, 72)
    world.apply()
    assert [r for r in extra if not project.joinpath(r).exists()] == []
    assert not project.joinpath("build/web").exists()


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="root lists every folder")
def test_one_unlistable_folder_does_not_hide_the_other_projects(world: World) -> None:
    project = world.project()
    locked = world.root / "other" / "data"
    locked.mkdir(parents=True)
    locked.chmod(0)
    try:
        plan = world.plan()
    finally:
        locked.chmod(0o700)
    assert [c.path for c in plan.candidates if c.category is Category.BUILD_OUTPUT] == [str(project)]
    assert any(s.path == str(locked) for s in plan.skipped)


def test_step_down_taking_the_job_dir_replaces_its_build_output(tmp_path: Path) -> None:
    # The step-down only counts the floor's own filesystem.
    world = World(tmp_path, root_free_floor_gib=1024.0 * 1024, floor_step_days=[1.0], root_mount=tmp_path)
    project = world.project()
    world.jobs.job_rows = [{"id": "j1", "event": "end", "where": str(project), "ts": "2020-01-01T00:00:00Z"}]
    world.ports = replace(world.ports, provenance=FakeProvenance(), evidence=FakeEvidence(), contents=FakeContents(), custody=FakeCustody())
    paths = [(c.category, c.path) for c in world.plan().candidates]
    assert paths == [(Category.CI_JOB, str(project))]


def test_bare_repository_in_the_output_keeps_the_project(world: World) -> None:
    project = world.project()
    bare = project / "build/vendor.git"
    (bare / "objects").mkdir(parents=True)
    (bare / "refs").mkdir()
    (bare / "HEAD").write_text("ref: refs/heads/main")
    world.age(project, 72)
    assert world.outputs() == []


def test_protected_paths_inside_the_output_stay(world: World) -> None:
    project = world.project()
    data = project / "build/journey-rollback/data"
    data.parent.mkdir(parents=True)
    data.write_text("x")
    world.age(project, 72)
    manifest, _ = world.apply()
    assert [e.outcome for e in manifest.entries] == [Outcome.DELETED]
    assert data.exists()


@pytest.mark.parametrize(
    ("during", "outcome"), [("job", Outcome.SKIPPED_RUNNING_JOB), ("write", Outcome.SKIPPED_RECENT)]
)
def test_changes_during_the_apply_scans_keep_the_project(world: World, during: str, outcome: Outcome) -> None:
    project = world.project()
    plan = world.plan()

    def mounts() -> set[str]:
        # The mount listing is the last scan before removal.
        if during == "job":
            world.jobs.job_rows = [{"id": "j1", "event": "start", "where": str(project)}]
        else:
            (project / "build/web/main.js").write_text("rebuilt")
        return set()

    world.docker.mount_sources = mounts  # type: ignore[method-assign]
    manifest, _ = world.apply(plan)
    assert [e.outcome for e in manifest.entries] == [outcome]
    assert project.joinpath("build/web/main.js").exists()
