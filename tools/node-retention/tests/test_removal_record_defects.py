"""Defects around removal records, cache markers and the mount table (docs/adr/node_disk_retention_adr.md, 0.25.0)."""

from __future__ import annotations

import gzip
import json
import os
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from node_retention.adapters.git_custody import GitCustody, _without_secrets
from node_retention.adapters.tree_contents import GzipTreeContents
from node_retention.application.applying import Applier
from node_retention.application.planning import Planner, Ports
from node_retention.domain.errors import EvidenceNotSavedError, FilesystemTypeUnknownError
from node_retention.domain.models import Outcome
from tests.fakes import (
    DAY,
    GIB,
    HOUR,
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
from tests.test_shm_trees import ROOT, _plan, _row

JOBS = "/data/agent-jobs"
TREE = f"{ROOT}/lane-g1"
MARKER = "owner=done\nrelease=requested\n"


def _finished(tmp_path: Path, contents: FakeContents):
    fs = FakeFs(root_free=20 * GIB)
    fs.add(TREE, 100, 30 * HOUR)
    rows = [_row("start", "7", "lane") | {"where": TREE}, _row("end", "7", "lane") | {"where": TREE}]
    settings, ports, ledger, plan = _plan(tmp_path, fs, rows)
    return fs, plan, Applier(settings, replace(ports, contents=contents), ledger, FakePublisher())


def test_an_old_file_list_goes_without_leaving_a_new_one(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    old = f"{settings.shm_evidence_dir.as_posix()}/files-a.jsonl.gz"
    fs = FakeFs(root_free=100 * GIB)
    fs.add(old, 10, 400 * DAY)
    contents = FakeContents()
    ports = Ports(
        fs=fs, procs=FakeProcs(), docker=FakeDocker(), clock=FakeClock(), jobs=FakeJobs(FakeLedger()),
        evidence=FakeEvidence(), contents=contents, custody=FakeCustody(),
    )
    plan = Planner(settings, ports).build()
    assert [c.path for c in plan.candidates] == [old]
    entry = Applier(settings, ports, FakeLedger(), FakePublisher()).apply(plan, "run", 1).entries[0]
    assert entry.outcome is Outcome.DELETED and entry.record is None and contents.recorded == []


def test_the_list_of_a_tree_that_stays_is_dropped(tmp_path: Path) -> None:
    contents = FakeContents()
    fs, plan, applier = _finished(tmp_path, contents)
    contents.on_record = lambda tree: fs.add(tree, 100, 0.0)  # somebody writes while the list is made
    entry = applier.apply(plan, "run", 1).entries[0]
    assert entry.outcome is Outcome.SKIPPED_RECENT and fs.exists(TREE)
    assert contents.discarded == ["/lists/run"] and entry.record is None


def test_the_list_of_a_failed_removal_is_kept(tmp_path: Path) -> None:
    """Part of the tree may be gone, so the list is the only account of it."""
    contents = FakeContents()
    fs, plan, applier = _finished(tmp_path, contents)

    def broken(path: str) -> None:
        raise OSError("disk error")

    fs.remove = broken  # type: ignore[method-assign]
    entry = applier.apply(plan, "run", 1).entries[0]
    assert entry.outcome is Outcome.FAILED and entry.record is not None and contents.discarded == []


def test_a_long_tree_name_can_be_recorded_and_a_failed_list_leaves_no_file(tmp_path: Path) -> None:
    tree = tmp_path / ("n" * 240)
    tree.mkdir()
    (tree / "a").write_text("x", encoding="utf-8")
    store = GzipTreeContents(tmp_path / "lists", GitCustody(drop_prefix=[]))
    assert Path(store.record(str(tree), "20261229T000000Z-1").files_list).is_file()

    class Broken(GitCustody):
        def heads(self, path: str):
            raise OSError("cannot read")

    with pytest.raises(EvidenceNotSavedError):
        GzipTreeContents(tmp_path / "other", Broken()).record(str(tree), "run")
    assert list((tmp_path / "other").iterdir()) == []


def test_a_repository_that_git_cannot_open_is_named_in_the_record(tmp_path: Path) -> None:
    good, broken = tmp_path / "t" / "good", tmp_path / "t" / "wt"
    good.mkdir(parents=True)
    broken.mkdir()
    subprocess.run(["git", "init", "-q", str(good)], check=True)
    (broken / ".git").write_text("gitdir: /nowhere/worktrees/wt\n", encoding="utf-8")
    found = GzipTreeContents(tmp_path / "lists", GitCustody(drop_prefix=[])).record(str(tmp_path / "t"), "run")
    by_name = {Path(r.path).name: r for r in found.repositories}
    assert by_name["wt"].unreadable and by_name["wt"].commit is None
    assert by_name["good"].unreadable is None
    with gzip.open(found.files_list, "rt", encoding="utf-8") as lines:
        assert os.path.join("wt", ".git") in {json.loads(line)[0] for line in lines}


@pytest.mark.parametrize(
    ("url", "shown"),
    [
        ("https://host?token=s3cret", "https://host"),
        ("https://user:s3cret@host/o/r.git", "https://host/o/r.git"),
        ("user:s3cret@host:o/r.git", "host:o/r.git"),
        ("git@host:o/r.git", "git@host:o/r.git"),
        ("/srv/git/r.git", "/srv/git/r.git"),
        ("ssh://host:2222/o/r.git", "ssh://host:2222/o/r.git"),
    ],
)
def test_a_remote_address_is_recorded_without_its_secret(url: str, shown: str) -> None:
    assert _without_secrets(url) == shown


@pytest.mark.parametrize("url", ["https://u:s3#cret@host/r", "https://u:s3/cret@host/r", "https://u:33/cret@host/r", "https://host?t=s3cret@x/r"])
def test_an_ambiguous_address_shows_nothing_of_the_secret(url: str) -> None:
    assert "cret" not in _without_secrets(url) and "s3" not in _without_secrets(url)


def _disk(tmp_path: Path, fs: FakeFs):
    rows = [_row("start", "1", "done"), _row("end", "1", "done")]
    return _plan(tmp_path, fs, rows, shm_jobs_root=JOBS, shm_stray_root=None)[3]


def test_one_unreadable_marker_keeps_its_tree_and_the_plan_goes_on(tmp_path: Path) -> None:
    fs = FakeFs(root_free=10 * GIB)
    fs.add(f"{JOBS}/done-g1", GIB, 8 * DAY)
    fs.add(f"{JOBS}/done-g2", GIB, 8 * DAY)
    fs.records[f"{JOBS}/done-g1/.agent-cache"] = "release=requested"  # no owner
    plan = _disk(tmp_path, fs)
    assert [c.path for c in plan.candidates] == [f"{JOBS}/done-g2"]
    assert "unreadable while judged" in {s.path: s.reason for s in plan.skipped}[f"{JOBS}/done-g1"]


def test_a_release_that_vanishes_does_not_bring_the_hourly_rules_to_a_disk(tmp_path: Path) -> None:
    fs = FakeFs(root_free=1024 * GIB)
    fs.add(f"{JOBS}/done-g1", GIB, 3 * HOUR)
    marker = f"{JOBS}/done-g1/.agent-cache"
    fs.records[marker] = MARKER
    assert [c.path for c in _disk(tmp_path / "a", fs).candidates] == [f"{JOBS}/done-g1"]
    fs.on_stats = lambda path: fs.records.pop(marker, None)
    assert _disk(tmp_path / "b", fs).candidates == []


def test_an_unknown_filesystem_type_fails_the_tmpfs_run_and_is_named_in_a_full_plan(tmp_path: Path) -> None:
    fs = FakeFs(root_free=100 * GIB)
    fs.add(TREE, 100, 30 * HOUR)
    fs.filesystems["/dev/shm"] = None
    with pytest.raises(FilesystemTypeUnknownError):
        _plan(tmp_path, fs)
    ports = Ports(
        fs=fs, procs=FakeProcs(), docker=FakeDocker(), clock=FakeClock(), jobs=FakeJobs(FakeLedger()),
        evidence=FakeEvidence(), contents=FakeContents(), custody=FakeCustody(),
    )
    plan = Planner(make_settings(tmp_path), ports).build()
    assert plan.candidates == []
    assert "filesystem type unknown" in {s.path: s.reason for s in plan.skipped}[ROOT]
