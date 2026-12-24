"""Exact named removal (docs/adr/node_disk_retention_adr.md, "Named entries (0.17.0)")."""

from __future__ import annotations

import json
from dataclasses import replace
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
    plan = node.plan("rel-1", "rel-2")
    assert plan.root_reclaimable_bytes == 1400
    manifest = node.apply(plan)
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
    procs, docker = FakeProcs(open_paths={f"{ROOT}/rel-1/app/x"}), FakeDocker(mounts={f"{ROOT}/rel-2"})
    node = Node(tmp_path, procs=procs, docker=docker)
    plan = node.plan("rel-1", "rel-2", "rel-10")
    assert [(s.path, s.reason) for s in plan.skipped] == [
        (f"{ROOT}/rel-1", "open by a process"), (f"{ROOT}/rel-2", "mounted in a container")
    ]
    assert [(e.candidate.path, e.outcome) for e in node.apply(plan).entries] == [(f"{ROOT}/rel-10", Outcome.DELETED)]


def test_an_entry_opened_after_the_plan_stays(tmp_path: Path) -> None:
    node = Node(tmp_path)
    plan = node.plan("rel-1")
    node.ports = replace(node.ports, procs=FakeProcs(open_paths={f"{ROOT}/rel-1/app/x"}))
    assert node.apply(plan).entries[0].outcome is Outcome.SKIPPED_OPEN


@pytest.mark.parametrize(("root", "name"), [
    ("/h", "ci"), ("/h", ".ssh"), ("/h/ci", "jra"), ("/h/ci", "uv-cache"), ("/h/ci", "evidence"), ("/h/ci", "ledger.jsonl.1"),
    ("/h/ci/x", "queue-archives"),
])
def test_what_the_policy_protects_cannot_be_named(tmp_path: Path, root: str, name: str) -> None:
    node = Node(tmp_path)
    node.fs.add(f"{root}/{name}", 1, 90 * DAY)
    with pytest.raises(NamedEntriesRefusedError):
        plan_named_entries(node.settings, node.ports, root, [name], reason="x", accepted={})


def test_the_state_directory_and_the_ledger_cannot_be_named(tmp_path: Path) -> None:
    node = Node(tmp_path)
    for field, path in (("state_dir", "/h/ci/tool/state"), ("ledger_path", "/h/ci/tool/jobs.db")):
        settings = node.settings.model_copy(update={field: Path(path)})
        node.fs.add("/h/ci/tool", 1, 90 * DAY)
        with pytest.raises(NamedEntriesRefusedError, match="own tools use"):
            plan_named_entries(settings, node.ports, "/h/ci", ["tool"], reason="x", accepted={})


def test_a_root_behind_a_symlink_is_refused_already_in_the_plan(tmp_path: Path) -> None:
    node = Node(tmp_path)
    node.fs.symlinks[ROOT] = "/srv/other"
    with pytest.raises(NamedEntriesRefusedError, match="symlink"):
        node.plan("rel-1")


class WritesDuring(FakeCustody):
    """Someone commits into the tree while its custody is read, for as many checks as `times` says."""

    def __init__(self, first_call: int) -> None:
        super().__init__()
        self.first_call, self.fs = first_call, None

    def unpreserved_work(self, path: str) -> str | None:
        found = super().unpreserved_work(path)
        if len(self.asked) >= self.first_call:
            self.fs.add(path, 700, 2 * HOUR)   # newer than the tree was, older than the plan
        return found


def test_a_write_during_the_custody_check_keeps_the_entry(tmp_path: Path) -> None:
    node = Node(tmp_path, custody=(custody := WritesDuring(1)))
    custody.fs = node.fs
    with pytest.raises(NamedEntriesRefusedError, match="written during"):
        node.plan("rel-1")
    node = Node(tmp_path, custody=(custody := WritesDuring(2)))
    custody.fs = node.fs
    assert node.apply(node.plan("rel-1")).entries[0].outcome is Outcome.SKIPPED_RECENT


def test_only_the_accepted_finding_is_accepted_at_removal(tmp_path: Path) -> None:
    custody = FakeCustody(work={f"{ROOT}/rel-1": "uncommitted changes", f"{ROOT}/rel-2": "uncommitted changes"})
    node = Node(tmp_path, custody=custody)
    plan = node.plan("rel-1", "rel-2", accepted={"rel-1": "exported", "rel-2": "exported"})
    custody.work[f"{ROOT}/rel-1"] = "2 unpushed commits"
    assert [e.outcome for e in node.apply(plan).entries] == [Outcome.SKIPPED_UNPRESERVED_SOURCE, Outcome.DELETED]


def test_an_unreadable_process_list_refuses_the_list(tmp_path: Path) -> None:
    class Unreadable(FakeProcs):
        def open_paths(self) -> set[str]:
            raise PermissionError("cannot read /proc/1/fd")

    with pytest.raises(NamedEntriesRefusedError, match="what is in use cannot be read"):
        Node(tmp_path, procs=Unreadable()).plan("rel-1")


def test_an_entry_written_after_the_plan_stays(tmp_path: Path) -> None:
    node = Node(tmp_path)
    plan = node.plan("rel-1")
    node.fs.add(f"{ROOT}/rel-1", 700, -HOUR)
    assert node.apply(plan).entries[0].outcome is Outcome.SKIPPED_RECENT
