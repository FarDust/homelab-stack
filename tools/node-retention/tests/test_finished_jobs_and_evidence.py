"""Finished jobs named by path, reads that cannot be renewed for ever, and evidence saved before a tree goes."""

from __future__ import annotations

import os
import tarfile
from datetime import UTC, datetime
from pathlib import Path

import pytest

from node_retention.adapters.evidence_archive import TarEvidenceArchive
from node_retention.application.applying import Applier
from node_retention.application.planning import Planner, Ports
from node_retention.domain.errors import EvidenceNotSavedError, LedgerRowInvalidError
from node_retention.domain.job_trees import named_trees
from node_retention.domain.ledger_rows import check_row
from node_retention.domain.models import Outcome, Plan
from tests.fakes import (
    GIB,
    HOUR,
    NOW,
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

JOBS = "/dev/shm/agent-jobs"


def row(event: str, where: str, hours_ago: float, job: str = "j1", pid: int = 500, **extra: object) -> dict[str, object]:
    ts = datetime.fromtimestamp(NOW - hours_ago * HOUR, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"event": event, "id": job, "who": "someone-else", "pid": pid, "where": where, "ts": ts, "what": "x", **extra}


def ports(fs: FakeFs, rows: list[dict[str, object]], evidence: FakeEvidence | None = None, alive: set[int] | None = None) -> Ports:
    procs = FakeProcs()
    procs.alive = alive or set()
    return Ports(
        fs=fs, procs=procs, docker=FakeDocker(), clock=FakeClock(), jobs=FakeJobs(FakeLedger(rows)),
        custody=FakeCustody(), evidence=evidence or FakeEvidence(), contents=FakeContents(),
    )


def plan(tmp: Path, fs: FakeFs, rows: list[dict[str, object]], alive: set[int] | None = None) -> Plan:
    return Planner(make_settings(tmp), ports(fs, rows, alive=alive)).build_shm()


@pytest.mark.parametrize("tree", [f"{JOBS}/build-x", "/dev/shm/pc-full-x"])
@pytest.mark.parametrize(
    ("event", "ended_h", "written_h", "read_h", "alive", "goes"),
    [
        ("end", 3, 3, 3, False, True),
        ("refused", 3, 3, 3, False, True),
        ("end", 1, 5, 5, False, False),  # the job ended an hour ago
        ("end", 3, 3, 0, False, False),  # read since: one extension
        ("end", 4.5, 4.5, 0, False, True),  # read again and again: the extension is over
        ("deferred", 5, 5, 5, True, False),  # still waits for admission
        ("start", 5, 5, 5, True, False),
        ("start", 5, 5, 5, False, False),  # its pid is gone, so nobody knows when it ended
    ],
)
def test_a_tree_goes_once_every_job_that_named_it_is_over(
    tmp_path: Path, tree: str, event: str, ended_h: float, written_h: float, read_h: float, alive: bool, goes: bool
) -> None:
    fs = FakeFs(100 * GIB)
    fs.add(tree, 1, written_h * HOUR, read_age_s=read_h * HOUR)
    result = plan(tmp_path, fs, [row(event, f"{tree}/repo", ended_h)], alive={500} if alive else set())
    assert [c.path for c in result.candidates] == ([tree] if goes else [])


@pytest.mark.parametrize(("written_h", "goes"), [(59, False), (61, True)])
def test_a_stray_read_for_ever_goes_after_one_bounded_extension(tmp_path: Path, written_h: float, goes: bool) -> None:
    fs = FakeFs(100 * GIB)
    fs.add("/dev/shm/stray", 1, written_h * HOUR, read_age_s=0)
    assert bool(plan(tmp_path, fs, []).candidates) is goes


@pytest.mark.parametrize(("written_h", "goes"), [(35, False), (37, True)])
def test_a_job_tree_without_a_ledger_row_goes_after_ceiling_and_extension(
    tmp_path: Path, written_h: float, goes: bool
) -> None:
    fs = FakeFs(100 * GIB)
    fs.add(f"{JOBS}/nobody", 1, written_h * HOUR, read_age_s=0)
    assert bool(plan(tmp_path, fs, []).candidates) is goes


def test_one_unfinished_job_keeps_the_tree_and_a_note_changes_nothing() -> None:
    tree = f"{JOBS}/a"
    done, note = row("end", tree, 5), row("note", tree, 1)
    assert named_trees([done, note], (JOBS,))[tree].ended_at == pytest.approx(NOW - 5 * HOUR)
    waiting = row("deferred", "/elsewhere", 1, job="j2", tmpdir=f"{tree}/tmp")
    undated = {**row("end", tree, 1, job="j3"), "ts": "yesterday"}
    for other in (waiting, undated):
        assert named_trees([done, other], (JOBS,))[tree].ended_at is None
    assert named_trees([row("end", JOBS, 5)], (JOBS, "/dev/shm")) == {}


def test_another_running_job_of_the_same_lane_keeps_the_tree(tmp_path: Path) -> None:
    fs = FakeFs(100 * GIB)
    tree = f"{JOBS}/build-x"
    fs.add(tree, 1, 5 * HOUR)
    rows = [row("end", tree, 5), row("start", "/elsewhere", 1, job="j2", pid=7)]
    assert plan(tmp_path, fs, rows, alive={7}).candidates == []
    assert len(plan(tmp_path, fs, rows, alive=set()).candidates) == 1


@pytest.mark.parametrize(("running", "goes"), [(True, False), (False, True)])
def test_a_dead_creators_tree_is_kept_while_its_lane_reads_it(tmp_path: Path, running: bool, goes: bool) -> None:
    fs = FakeFs(100 * GIB)
    tree = f"{JOBS}/made-by-hand"
    fs.add(tree, 1, 5 * HOUR, read_age_s=0)
    fs.records[f"{tree}/.agent-job"] = "who=someone-else id=x created=t\n900 1\n"
    rows = [row("start", "/elsewhere", 1, job="j2", pid=7)]
    assert bool(plan(tmp_path, fs, rows, alive={7} if running else set()).candidates) is goes


@pytest.mark.parametrize("value", [None, ["/dev/shm/agent-jobs/a"], 3])
def test_a_malformed_tmpdir_stops_the_run(value: object) -> None:
    with pytest.raises(LedgerRowInvalidError):
        check_row({**row("start", "/h", 1), "tmpdir": value}, "line 1")


@pytest.mark.parametrize("change", ["write", "open", "mount", "job"])
def test_a_tree_taken_during_the_copy_stays(tmp_path: Path, change: str) -> None:
    fs, tree = FakeFs(100 * GIB), f"{JOBS}/a"
    fs.add(tree, 1, 100 * HOUR)
    p, settings = ports(fs, []), make_settings(tmp_path)

    def save(path: str) -> str:
        if change == "write":
            fs.add(tree, 1, 0)
        elif change == "open":
            p.procs.open = {f"{tree}/f"}
        elif change == "mount":
            p.docker.mounts = {tree}
        else:
            p.jobs.ledger.job_rows.append(row("start", tree, 0, pid=7))
            p.procs.alive = {7}
        return "saved"

    p.evidence.save = save
    planned = Planner(settings, p).build_shm()
    assert len(planned.candidates) == 1
    Applier(settings, p, FakeLedger(), FakePublisher()).apply(planned, "r", 1)
    assert fs.removed == []


def test_evidence_is_saved_first_and_a_failed_copy_keeps_the_tree(tmp_path: Path) -> None:
    fs = FakeFs(100 * GIB)
    good, bad = f"{JOBS}/good", f"{JOBS}/bad"
    for tree in (good, bad):
        fs.add(tree, 1, 100 * HOUR)
    evidence = FakeEvidence(fails={bad})
    p, settings, ledger = ports(fs, [], evidence), make_settings(tmp_path), FakeLedger()
    manifest = Applier(settings, p, ledger, FakePublisher()).apply(Planner(settings, p).build_shm(), "r", 1)
    outcome = {e.candidate.path: (e.outcome, e.detail) for e in manifest.entries}
    assert fs.removed == [good] and evidence.saved == [good]
    assert "evidence saved to" in outcome[good][1]
    assert outcome[bad][0] is Outcome.SKIPPED_UNSAFE and "evidence not saved" in outcome[bad][1]


def archive(tmp_path: Path, limit: int = 1000) -> TarEvidenceArchive:
    return TarEvidenceArchive(tmp_path / "out", ["*.json", "*.log"], ["receipts", "evidence"], limit)


def test_the_archive_holds_the_evidence_files_only(tmp_path: Path) -> None:
    tree = tmp_path / "tree"
    (tree / "receipts" / "run1").mkdir(parents=True)
    (tree / "src").mkdir()
    for name in ("abort.json", "run.log", "receipts/run1/a.bin", "src/b.json", "code.py"):
        (tree / name).write_text(name)
    os.link(tree / "abort.json", tree / "same.json")
    saved = archive(tmp_path).save(str(tree))
    assert saved is not None
    with tarfile.open(saved) as tar:
        assert sorted(tar.getnames()) == ["abort.json", "receipts/run1/a.bin", "run.log", "same.json"]
        member = tar.extractfile("same.json")
        assert member is not None and member.read() == b"abort.json"
    assert [p.name for p in (tmp_path / "out").iterdir()] == [Path(saved).name]
    if os.name != "nt":
        assert Path(saved).stat().st_mode & 0o777 == 0o600


def test_a_second_attempt_never_replaces_the_first_archive(tmp_path: Path) -> None:
    tree = tmp_path / "tree"
    (tree / "receipts").mkdir(parents=True)
    for name in ("a.json", "b.json"):
        (tree / "receipts" / name).write_text(name)
    first = archive(tmp_path).save(str(tree))
    (tree / "receipts" / "a.json").unlink()
    second = archive(tmp_path).save(str(tree))
    assert first is not None and second is not None and first != second
    with tarfile.open(first) as tar:
        assert len(tar.getnames()) == 2


def test_the_same_evidence_reuses_its_archive(tmp_path: Path) -> None:
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "a.json").write_text("1")
    assert archive(tmp_path).save(str(tree)) == archive(tmp_path).save(str(tree))
    assert len(list((tmp_path / "out").iterdir())) == 1


@pytest.mark.skipif(os.name == "nt", reason="needs POSIX links")
def test_links_among_the_evidence_lose_nothing(tmp_path: Path) -> None:
    tree = tmp_path / "tree"
    (tree / "receipts" / "run1").mkdir(parents=True)
    (tree / "src").mkdir()
    (tree / "src" / "real").write_text("content")
    (tree / "latest.log").symlink_to("src/real")
    (tree / "receipts" / "latest").symlink_to("run1")
    (tree / "receipts" / "gone").symlink_to("nowhere")
    (tree / "receipts" / "outside").symlink_to(tmp_path)
    saved = archive(tmp_path).save(str(tree))
    assert saved is not None
    with tarfile.open(saved) as tar:
        member = tar.extractfile("latest.log")
        assert tar.getnames() == ["latest.log"] and member is not None and member.read() == b"content"
    (tree / "receipts" / "other").symlink_to("../src")
    with pytest.raises(EvidenceNotSavedError, match="not copied"):
        archive(tmp_path).save(str(tree))


@pytest.mark.parametrize("last", ["end", "start"])  # "start": the job died without an end row
@pytest.mark.parametrize(
    "tree",
    [f"{JOBS}/busy-x", f"{JOBS}/build-x", f"{JOBS}/20261113T021820Z-111", "/dev/shm/busy-x", "/dev/shm/build-x", "/dev/shm/build-12345"],
)
def test_every_read_counts_while_a_lane_of_the_tree_works(tmp_path: Path, tree: str, last: str) -> None:
    rows = [row(last, tree, 90) | {"who": "busy"}, row("start", "/elsewhere", 1, job="j2", pid=7) | {"who": "busy"}]
    fs = FakeFs(100 * GIB)
    fs.add(tree, 1, 100 * HOUR, read_age_s=0.5 * HOUR)
    assert plan(tmp_path, fs, rows, alive={7}).candidates == []
    assert len(plan(tmp_path, fs, rows).candidates) == 1


def test_no_evidence_makes_no_archive_and_too_much_raises(tmp_path: Path) -> None:
    tree = tmp_path / "tree"
    tree.mkdir()
    assert archive(tmp_path).save(str(tree)) is None and not (tmp_path / "out").exists()
    (tree / "big.log").write_text("x" * 1001)
    with pytest.raises(EvidenceNotSavedError, match="over the limit"):
        archive(tmp_path).save(str(tree))


def test_an_archive_that_cannot_be_written_raises(tmp_path: Path) -> None:
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "a.json").write_text("1")
    (tmp_path / "out").write_text("a file where the folder should be")
    with pytest.raises(EvidenceNotSavedError):
        archive(tmp_path).save(str(tree))
