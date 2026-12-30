"""Models in tool caches, on a real filesystem: over budget and under the floor they stay, and ordinary caches still go."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

import pytest

from node_retention.adapters.build_outputs import LocalBuildOutputs
from node_retention.adapters.local import LocalFileSystem
from node_retention.application.planning import Planner, Ports
from node_retention.domain.errors import IncompleteTreeError
from node_retention.domain.protection import NotWhen
from tests.fakes import (
    NOW,
    PROTECTED,
    FakeClock,
    FakeContents,
    FakeCustody,
    FakeDocker,
    FakeEvidence,
    FakeJobs,
    FakeLedger,
    FakeProcs,
    make_settings,
)

pytestmark = pytest.mark.skipif(os.name == "nt", reason="the walk is written for Linux")
OLD = NOW - 40 * 86400
FOLDERS = ("models--org--one", "models--org--two")


def _file(path: Path, size: int = 4096) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    return path


def _age(root: Path) -> None:
    for entry in [*root.rglob("*"), root]:
        os.utime(entry, (OLD, OLD))


class OldTimes(LocalFileSystem):
    """The change time cannot be set, and the tool distrusts an old write time beside a new one."""

    def stats(self, path: str):
        return super().stats(path).model_copy(update={"newest_mtime": OLD, "newest_atime": OLD, "newest_ctime": OLD})


def _plan(tmp_path: Path, fs: LocalFileSystem | None = None, **settings: object):
    cache = tmp_path / "home" / ".cache"
    _age(cache)
    ports = Ports(
        fs=fs or OldTimes(PROTECTED), procs=FakeProcs(), docker=FakeDocker(), clock=FakeClock(), jobs=FakeJobs(FakeLedger()),
        evidence=FakeEvidence(), contents=FakeContents(), custody=FakeCustody(),
    )
    options = {"cache_roots": [cache], "cache_units": [], "stale_file_units": [], "cache_budget_gib": 0.0, **settings}
    # Every root lies below `tmp_path`: a plan on the real `/tmp` would read the machine that runs the tests.
    options |= {
        "home": tmp_path / "home", "ci_root": tmp_path / "ci", "tmp_root": tmp_path / "tmp", "pytest_scratch_roots": [],
        "shm_jobs_root": tmp_path / "jobs", "shm_stray_root": None, "ci_scratch_roots": [], "ci_job_roots": [],
    }
    plan = Planner(make_settings(tmp_path, **options), ports).build()
    return cache, plan, {c.path for c in plan.candidates}


@pytest.mark.parametrize("floor", [0.0, 10**6])
@pytest.mark.parametrize("globs", [["*/nothing"], []])
def test_model_folders_stay_over_budget_and_under_the_floor(tmp_path: Path, floor: float, globs: list[str]) -> None:
    cache = tmp_path / "home" / ".cache"
    for name in (*FOLDERS, "tool"):
        _file(cache / name / "data")
    _, plan, chosen = _plan(tmp_path, root_free_floor_gib=floor, protected_globs=globs, root_mount=tmp_path)
    assert str(cache / "tool") in chosen
    assert not chosen & {str(cache / name) for name in FOLDERS}
    reasons = {s.path: s.reason for s in plan.skipped}
    assert all("protected data" in reasons[str(cache / name)] for name in FOLDERS)


def test_a_weight_file_in_any_folder_keeps_it_and_its_bytes_do_not_count(tmp_path: Path) -> None:
    cache = tmp_path / "home" / ".cache"
    _file(cache / "mine" / "deep" / "own.safetensors")
    _file(cache / "tool" / "data")
    _, plan, chosen = _plan(tmp_path)
    assert chosen == {str(cache / "tool")}
    assert plan.budget_used_bytes == LocalFileSystem(PROTECTED).stats(str(cache / "tool")).size_bytes


def test_a_second_link_to_a_weight_file_is_found(tmp_path: Path) -> None:
    first = _file(tmp_path / "t" / "a" / "data")
    (tmp_path / "t" / "b").mkdir()
    os.link(first, tmp_path / "t" / "b" / "m.gguf")
    assert LocalFileSystem(PROTECTED).stats(str(tmp_path / "t")).protected is not None


def test_a_known_library_copy_does_not_keep_its_tree_and_reading_it_is_no_use(tmp_path: Path) -> None:
    copy = _file(tmp_path / "t" / "m.tflite")
    digest = hashlib.sha256(copy.read_bytes()).hexdigest()
    _age(tmp_path / "t")
    exact = NotWhen(why="a library copy", below_bytes=8192, file_names=("*.tflite",), sha256=(digest,))
    group = PROTECTED.groups[0].model_copy(update={"not_when": (exact,)})
    known = PROTECTED.model_copy(update={"groups": (group,)})
    assert LocalFileSystem(PROTECTED).stats(str(tmp_path / "t")).protected is not None
    assert LocalFileSystem(known).stats(str(tmp_path / "t")).protected is None
    assert copy.stat().st_atime == OLD


def test_an_unreadable_folder_keeps_its_cache_and_the_rest_goes_on(tmp_path: Path) -> None:
    class Refuses(OldTimes):
        def stats(self, path: str):
            if path.endswith("/locked"):
                raise IncompleteTreeError("cannot list candidate tree directory")
            return super().stats(path)

    cache = tmp_path / "home" / ".cache"
    _file(cache / "locked" / "data")
    _file(cache / "tool" / "data")
    _, _, chosen = _plan(tmp_path, Refuses(PROTECTED))
    assert chosen == {str(cache / "tool")}


def test_old_file_pruning_leaves_weights_and_model_folders(tmp_path: Path) -> None:
    root = tmp_path / "unit"
    weight, hub = _file(root / "x" / "m.ckpt"), _file(root / "models--org--name" / "ref")
    plain = _file(root / "x" / "data")
    _age(root)
    LocalFileSystem(PROTECTED).prune_stale_files(str(root), NOW, lambda: set())
    assert weight.exists() and hub.exists() and not plain.exists()


def test_build_output_with_a_weight_file_is_split_around_it(tmp_path: Path) -> None:
    weight, plain = _file(tmp_path / "build" / "a" / "m.onnx"), _file(tmp_path / "build" / "b" / "data")
    split = LocalBuildOutputs(PROTECTED).partition(str(tmp_path / "build"), [])
    assert split.kept == [str(weight)] and split.removals == [str(plain.parent)]
