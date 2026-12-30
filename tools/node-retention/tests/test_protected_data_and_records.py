"""Protected data is never removed, and every removal first records files, commits and owners."""

from __future__ import annotations

import gzip
import json
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from node_retention.adapters.git_custody import GitCustody
from node_retention.adapters.tree_contents import GzipTreeContents
from node_retention.application.applying import Applier
from node_retention.application.safety import unsafe_reason
from node_retention.domain.errors import EvidenceNotSavedError
from node_retention.domain.models import Manifest, Outcome
from node_retention.domain.protection import ProtectedItem
from tests.fakes import GIB, HOUR, PROTECTED, FakeContents, FakeFs, FakePublisher, make_settings
from tests.test_shm_trees import ROOT, _plan, _row

TREE = f"{ROOT}/lane-g1"


@pytest.mark.parametrize("path", ["/srv/media", "/srv/media/tv/show", "/srv", "/srv/x/models--org--name"])
def test_listed_roots_and_folders_are_refused_whatever_the_settings_allow(tmp_path: Path, path: str) -> None:
    found = unsafe_reason(make_settings(tmp_path, cache_roots=["/srv"]), FakeFs(root_free=GIB), path, set(), set())
    assert found is not None and found[0] is Outcome.SKIPPED_PROTECTED


def _apply(tmp_path: Path, contents: FakeContents, arrives: ProtectedItem | None = None):
    fs = FakeFs(root_free=20 * GIB)
    fs.add(TREE, 100, 30 * HOUR)
    rows = [_row("start", "7", "lane") | {"where": TREE}, _row("end", "7", "lane") | {"where": TREE, "result": "exit=0"}]
    settings, ports, ledger, plan = _plan(tmp_path, fs, rows)
    assert [c.path for c in plan.candidates] == [TREE]
    if arrives:
        fs.protected[TREE] = arrives
    applier = Applier(settings, replace(ports, contents=contents), ledger, FakePublisher())
    return fs, applier, applier.apply(plan, "run", 1).entries[0]


def test_the_manifest_on_disk_names_files_and_owner_before_the_tree_goes(tmp_path: Path) -> None:
    fs = FakeFs(root_free=20 * GIB)
    fs.add(TREE, 100, 30 * HOUR)
    rows = [_row("start", "7", "lane") | {"where": TREE}, _row("end", "7", "lane") | {"where": TREE, "result": "exit=0"}]
    settings, ports, ledger, plan = _plan(tmp_path, fs, rows)
    applier = Applier(settings, ports, ledger, FakePublisher())
    seen: list[Manifest] = []
    remove = fs.remove

    def spy(path: str) -> None:
        seen.append(Manifest.model_validate_json(applier.manifest_path("run").read_text(encoding="utf-8")))
        remove(path)

    fs.remove = spy  # type: ignore[method-assign]
    applier.apply(plan, "run", 1)
    record = seen[0].entries[0].record
    assert record is not None and seen[0].entries[0].outcome is None
    assert record.owners == ["lane"] and record.jobs[0].result == "exit=0" and record.contents.files == 1


def test_a_tree_that_cannot_be_recorded_or_received_a_model_after_the_plan_stays(tmp_path: Path) -> None:
    fs, _, entry = _apply(tmp_path / "a", FakeContents(fails={TREE}))
    assert entry.outcome is Outcome.SKIPPED_UNSAFE and fs.exists(TREE)
    fs, _, entry = _apply(tmp_path / "b", FakeContents(), arrives=PROTECTED.file("/x/m.gguf", 5000))
    assert entry.outcome is Outcome.SKIPPED_PROTECTED and fs.exists(TREE)


def test_the_real_store_lists_files_and_commits_without_credentials(tmp_path: Path) -> None:
    tree = tmp_path / "tree"
    repo = tree / "src"
    repo.mkdir(parents=True)
    (tree / "notes.txt").write_text("x", encoding="utf-8")

    def git(*args: str) -> str:
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
        return subprocess.run(["git", "-C", str(repo), *identity, *args], check=True, capture_output=True, text=True).stdout.strip()

    git("init", "-q")
    (repo / "a.py").write_text("a", encoding="utf-8")
    git("add", ".")
    git("commit", "-qm", "one")
    git("remote", "add", "origin", "https://user:s3cret@example.com/o/r.git?token=abc")
    found = GzipTreeContents(tmp_path / "lists", GitCustody(drop_prefix=[])).record(str(tree), "run")
    assert found.repositories[0].commit == git("rev-parse", "HEAD")
    assert found.repositories[0].remotes == ["https://example.com/o/r.git"]
    with gzip.open(found.files_list, "rt", encoding="utf-8") as lines:
        names = {json.loads(line)[0].replace("\\", "/") for line in lines}
    assert {"notes.txt", "src/a.py"} <= names and found.files == len(names)
    with pytest.raises(EvidenceNotSavedError):
        GzipTreeContents(tmp_path / "lists", GitCustody(drop_prefix=[])).record(str(tmp_path / "gone"), "run")
