"""The owner's list of protected data: one file for every cleaner, checked with cases that the other readers share."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from node_retention.application.kept_copies import kept_for_owner
from node_retention.application.planning import Planner, Ports
from node_retention.domain.errors import ProtectedDataListError
from node_retention.protected_data_file import read_protected_data
from tests.fakes import (
    DAY,
    GIB,
    HOUR,
    LIST_FILE,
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
    make_settings,
)

CASES = json.loads(LIST_FILE.with_name("protected_data_cases.json").read_text(encoding="utf-8"))


def test_the_list_holds_only_what_the_owner_approved() -> None:
    assert [g.id for g in PROTECTED.groups] == ["models", "jellyfin", "game_saves", "minecraft_worlds"]
    assert [r for g in PROTECTED.groups for r in g.roots] == ["/srv/media"]


@pytest.mark.parametrize(("tag", "rule"), CASES["images"])
def test_shared_image_cases(tag: str, rule: str | None) -> None:
    found = PROTECTED.image([tag])
    assert (found.name if found else None) == rule


@pytest.mark.parametrize(("path", "size", "group"), CASES["files"])
def test_shared_file_cases(path: str, size: int | None, group: str | None) -> None:
    found = PROTECTED.file(path, size)
    assert (found.group if found else None) == group


@pytest.mark.parametrize(("path", "size", "sha256", "group"), CASES["content"])
def test_shared_content_cases(path: str, size: int, sha256: str | None, group: str | None) -> None:
    found = PROTECTED.file(path, size, lambda _: sha256)
    assert (found.group if found else None) == group


def test_only_a_small_file_that_an_exact_exception_names_is_read() -> None:
    read: list[str] = []
    for path, size in (("/x/m.gguf", 10), ("/x/big.tflite", GIB), ("/x/plain.txt", 10), ("/x/small.tflite", 10)):
        PROTECTED.file(path, size, lambda p: read.append(p))
    assert read == ["/x/small.tflite"]


@pytest.mark.parametrize(("path", "group", "decides"), CASES["folders"])
def test_shared_folder_cases(path: str, group: str | None, decides: str | None) -> None:
    found = PROTECTED.root(path) or PROTECTED.folder(path)
    assert (found.group, found.path) == (group, decides) if found else (group, decides) == (None, None)


@pytest.mark.parametrize(
    "change",
    [
        {"schema_version": 2}, {"image_names": [{"name": "**", "why": "all"}]}, {"groups": []}, {"extra": 1},
        {"groups": [{"id": "a", "label": "a"}]}, {"groups": [{"id": "a", "label": "a", "file_names": ["*.a*"]}]},
        {"groups": [{"id": "a", "label": "a", "file_names": ["*.GGUF"]}]}, {"groups": [{"id": "a", "label": "a", "roots": ["/"]}]},
        {"groups": [{"id": "a", "label": "a", "file_names": ["*.a"], "not_when": [{"why": "x", "below_bytes": 5}]}]},
    ],
)
def test_a_list_that_is_not_valid_stops_the_run(tmp_path: Path, change: dict[str, object]) -> None:
    path = tmp_path / "list.json"
    path.write_text(json.dumps(json.loads(LIST_FILE.read_text(encoding="utf-8")) | change), encoding="utf-8")
    with pytest.raises(ProtectedDataListError):
        read_protected_data(path)


def test_without_the_list_nothing_is_planned(tmp_path: Path) -> None:
    fs = FakeFs(root_free=GIB)
    fs.add("/h/.cache/tool", GIB, 90 * DAY)
    with pytest.raises(ProtectedDataListError, match="nothing is removed"):
        _plan(tmp_path, fs, protected_data_file=tmp_path / "gone.json")


def test_the_list_of_kept_copies_does_not_need_docker_usage(tmp_path: Path) -> None:
    class Broken(FakeDocker):
        def dangling_images(self):
            raise AssertionError("not needed for files")

    fs = FakeFs(root_free=100 * GIB)
    fs.add("/h/.cache/old", GIB, 90 * DAY)
    fs.protected["/h/.cache/old"] = PROTECTED.file("/x/m.gguf", GIB)
    ports = replace(_ports(fs), docker=Broken())
    plan = Planner(make_settings(tmp_path), ports).build(docker_data=False)
    assert [r.path for r in kept_for_owner(plan.skipped)] == ["/h/.cache/old"]


def _ports(fs: FakeFs) -> Ports:
    return Ports(
        fs=fs, procs=FakeProcs(), docker=FakeDocker(), clock=FakeClock(), jobs=FakeJobs(FakeLedger()),
        evidence=FakeEvidence(), contents=FakeContents(), custody=FakeCustody(),
    )


def _plan(tmp_path: Path, fs: FakeFs, **settings: object):
    return Planner(make_settings(tmp_path, **settings), _ports(fs)).build()


def test_old_copies_are_listed_for_the_owner_and_recent_ones_are_not(tmp_path: Path) -> None:
    fs = FakeFs(root_free=100 * GIB)
    model = PROTECTED.file("/x/m.gguf", GIB)
    for name, size, age in (("old", GIB, 90 * DAY), ("older", 2 * GIB, 95 * DAY), ("recent", GIB, HOUR)):
        fs.add(f"/h/.cache/{name}", size, age)
        fs.protected[f"/h/.cache/{name}"] = model
    plan = _plan(tmp_path, fs)
    assert plan.candidates == []
    rows = kept_for_owner(plan.skipped)
    assert [(r.path, r.group) for r in rows] == [("/h/.cache/older", "models"), ("/h/.cache/old", "models")]


def test_a_model_in_a_file_cache_does_not_keep_the_other_old_files(tmp_path: Path) -> None:
    fs = FakeFs(root_free=GIB)
    unit = "/h/ci/uv-cache"
    fs.add(unit, 20 * GIB, 90 * DAY)
    fs.protected[unit] = PROTECTED.file(f"{unit}/m.gguf", GIB)
    fs.stale[unit] = 5 * GIB
    plan = _plan(tmp_path, fs, cache_units=[], stale_file_units=[unit])
    assert [(c.action, c.path) for c in plan.candidates] == [("prune_stale_files", unit)]
