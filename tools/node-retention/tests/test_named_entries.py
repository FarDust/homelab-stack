"""Exact named removal (docs/adr/node_disk_retention_adr.md, "Named entries (0.17.0)")."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from node_retention.application.applying import Applier
from node_retention.application.named_entries import plan_named_entries
from node_retention.application.planning import Ports
from node_retention.domain.errors import NamedEntriesRefusedError
from node_retention.domain.models import Category, Outcome
from tests.fakes import (
    DAY,
    GIB,
    HOUR,
    FakeClock,
    FakeCustody,
    FakeDocker,
    FakeFs,
    FakeJobs,
    FakeLedger,
    FakeProcs,
    FakePublisher,
    make_settings,
)

ROOT = "/h/ci/launcher"


class Node:
    def __init__(self, tmp_path: Path, **ports: object) -> None:
        self.fs = FakeFs(root_free=5 * GIB)
        for name in ("rel-1", "rel-2", "rel-10"):
            self.fs.add(f"{ROOT}/{name}", 700, 1 * DAY)
        self.ledger = FakeLedger()
        self.settings = make_settings(tmp_path)
        chosen: dict[str, object] = {
            "procs": FakeProcs(), "docker": FakeDocker(), "custody": FakeCustody(), "jobs": FakeJobs(self.ledger)
        }
        self.ports = Ports(fs=self.fs, clock=FakeClock(), **(chosen | ports))  # type: ignore[arg-type]

    def plan(self, *names: str, reason: str = "owner asked", accepted: dict[str, str] | None = None):
        return plan_named_entries(self.settings, self.ports, ROOT, list(names), reason=reason, accepted=accepted or {})

    def apply(self, plan):
        return Applier(self.settings, self.ports, self.ledger, FakePublisher()).apply(plan, "run-1", 4242)


def test_only_the_named_entries_go_and_the_manifest_says_why(tmp_path: Path) -> None:
    node = Node(tmp_path)
    manifest = node.apply(node.plan("rel-1", "rel-2"))
    assert [e.outcome for e in manifest.entries] == [Outcome.DELETED, Outcome.DELETED]
    assert not node.fs.exists(f"{ROOT}/rel-1") and node.fs.exists(f"{ROOT}/rel-10")
    saved = json.loads((node.settings.state_dir / "manifest-run-1.json").read_text(encoding="utf-8"))
    assert [e["candidate"]["path"] for e in saved["entries"]] == [f"{ROOT}/rel-1", f"{ROOT}/rel-2"]
    assert saved["entries"][0]["candidate"]["reason"] == "owner asked"
    assert saved["entries"][0]["candidate"]["category"] == Category.NAMED


@pytest.mark.parametrize("bad", ["rel-*", "../ci", "a/b", "..", ".", " rel-1", "absent"])
def test_one_doubtful_name_refuses_the_whole_list(tmp_path: Path, bad: str) -> None:
    node = Node(tmp_path)
    with pytest.raises(NamedEntriesRefusedError):
        node.plan("rel-2", bad)
    assert node.fs.exists(f"{ROOT}/rel-2")


def test_empty_repeated_and_unexplained_lists_are_refused(tmp_path: Path) -> None:
    node = Node(tmp_path)
    with pytest.raises(NamedEntriesRefusedError, match="no entry was named"):
        node.plan()
    with pytest.raises(NamedEntriesRefusedError, match="named twice"):
        node.plan("rel-1", "rel-1")
    with pytest.raises(NamedEntriesRefusedError, match="reason is required"):
        node.plan("rel-1", reason=" ")


def test_a_directory_outside_the_retention_roots_is_refused(tmp_path: Path) -> None:
    node = Node(tmp_path)
    node.fs.add("/etc/ssh", 1, 90 * DAY)
    with pytest.raises(NamedEntriesRefusedError, match="outside the configured retention roots"):
        plan_named_entries(node.settings, node.ports, "/etc", ["ssh"], reason="x", accepted={})


def test_unpreserved_git_work_needs_an_acceptance_that_reaches_the_manifest(tmp_path: Path) -> None:
    node = Node(tmp_path, custody=FakeCustody(work={f"{ROOT}/rel-1": "uncommitted changes"}))
    with pytest.raises(NamedEntriesRefusedError, match="uncommitted changes"):
        node.plan("rel-1")
    with pytest.raises(NamedEntriesRefusedError, match="not named"):
        node.plan("rel-2", accepted={"rel-1": "exported"})
    with pytest.raises(NamedEntriesRefusedError, match="without a reason"):
        node.plan("rel-1", accepted={"rel-1": ""})
    plan = node.plan("rel-1", accepted={"rel-1": "exported source of tag v1"})
    assert plan.candidates[0].reason == "owner asked; unpreserved work accepted (uncommitted changes): exported source of tag v1"


def test_unknown_custody_counts_as_unpreserved(tmp_path: Path) -> None:
    node = Node(tmp_path, custody=FakeCustody(unknown={f"{ROOT}/rel-1"}))
    with pytest.raises(NamedEntriesRefusedError, match="source custody unknown"):
        node.plan("rel-1")


def test_an_entry_in_use_stays_and_the_others_go(tmp_path: Path) -> None:
    node = Node(tmp_path, procs=FakeProcs(open_paths={f"{ROOT}/rel-1/app/x"}), docker=FakeDocker(mounts={f"{ROOT}/rel-2"}))
    manifest = node.apply(node.plan("rel-1", "rel-2", "rel-10"))
    assert [e.outcome for e in manifest.entries] == [Outcome.SKIPPED_OPEN, Outcome.SKIPPED_MOUNTED, Outcome.DELETED]


def test_an_entry_written_after_the_plan_stays(tmp_path: Path) -> None:
    node = Node(tmp_path)
    plan = node.plan("rel-1")
    node.fs.add(f"{ROOT}/rel-1", 700, -HOUR)
    assert node.apply(plan).entries[0].outcome is Outcome.SKIPPED_RECENT
