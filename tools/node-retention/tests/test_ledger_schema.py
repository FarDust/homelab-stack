"""Job ledger row schema (docs/adr/node_disk_retention_adr.md, amendment 0.11.4): a row that parses but has a field
of the wrong type stops plan and apply instead of being skipped, so a live job always protects its dir."""

from __future__ import annotations

import errno
import json
import os
from pathlib import Path

import pytest

from node_retention.adapters.local import JsonlLedger
from node_retention.application.applying import Applier
from node_retention.application.planning import Planner, Ports
from node_retention.domain.errors import LedgerRowInvalidError, LedgerUnreadableError, LedgerWriteError
from node_retention.domain.models import Category, Outcome
from node_retention.domain.rules import running_job_paths
from tests.fakes import (
    DAY,
    GIB,
    FakeClock,
    FakeCustody,
    FakeDocker,
    FakeFs,
    FakeLedger,
    FakeProcs,
    FakeProvenance,
    FakePrs,
    FakePublisher,
    make_settings,
)
from tests.test_root_floor import CI, _job, _paths

SECRET = "s3cret-token-value"


def _write(path: Path, rows: list[object]) -> Path:
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return path


def _raises_on(path: Path, line: int, field: str) -> LedgerRowInvalidError:
    with pytest.raises(LedgerRowInvalidError) as caught:
        JsonlLedger(path).rows()
    assert f"line {line}" in str(caught.value) and f"field '{field}'" in str(caught.value)
    assert caught.value.field == field and SECRET not in str(caught.value)
    assert isinstance(caught.value, LedgerUnreadableError)  # every caller already fails closed on this type
    return caught.value


def test_an_integer_id_on_a_live_job_row_stops_the_read(tmp_path: Path) -> None:
    path = _write(tmp_path / "l.jsonl", [
        {"event": "end", "id": "a", "pid": 1, "where": "/h/ci/b/r019"},
        {"event": "start", "id": 7, "pid": 4242, "where": "/h/ci/b/r019/sub"},
    ])  # fmt: skip
    _raises_on(path, 2, "id")


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("id", ""),
        ("id", None),
        ("id", ["x"]),
        ("pid", SECRET),
        ("pid", True),
        ("pid", -1),
        ("pid", 1.5),
        ("pid", None),
        ("event", 3),
        ("ts", 1700000000),
        ("who", {"name": SECRET}),
        ("what", 2),
        ("where", 5),
        ("where_fs", ["/h/ci/x"]),
        ("workdir", None),
    ],
)
def test_a_wrong_typed_field_names_the_line_and_field_never_the_value(
    tmp_path: Path, field: str, value: object
) -> None:
    row: dict[str, object] = {"ts": "2026-12-01T00:00:00Z", "event": "start", "id": "j", "pid": 1, "where": "/x"}
    row[field] = value
    path = _write(tmp_path / "l.jsonl", [{"event": "note", "who": "w"}, row])
    _raises_on(path, 2, field)


def test_an_id_without_an_event_is_invalid(tmp_path: Path) -> None:
    _raises_on(_write(tmp_path / "l.jsonl", [{"id": "j", "pid": 1}]), 1, "id")


def test_a_missing_pid_stays_valid_and_keeps_the_job_running(tmp_path: Path) -> None:
    path = _write(tmp_path / "l.jsonl", [{"event": "start", "id": "j", "where": "/h/ci/b/r019/sub"}])
    rows = JsonlLedger(path).rows()
    assert running_job_paths(rows, lambda pid: False) == {"/h/ci/b/r019/sub"}


def test_free_form_fields_and_label_wheres_stay_valid(tmp_path: Path) -> None:
    rows = [
        {"ts": "2026-12-01T00:00:00Z", "event": "start", "id": "j", "pid": 1, "where": "abc123-update-fix",
         "where_fs": "tmpfs", "cpu_some_avg10": 3, "fit_free_cores": 1.5, "shadow": True, "gc_removed": ["a"]},
        {"event": "note", "who": "w", "what": "x", "note": "text"},
        {"at": "2026-12-01T00:00:00Z", "kind": "host"},
    ]  # fmt: skip
    assert JsonlLedger(_write(tmp_path / "l.jsonl", rows)).rows() == rows


def test_mixed_rows_fail_closed_unless_the_bad_one_is_old_and_tolerated(tmp_path: Path) -> None:
    good = {"ts": "2026-12-01T00:00:00Z", "event": "end", "id": "a", "pid": 1}
    old_bad = {"ts": "2020-01-01T00:00:00Z", "event": "end", "id": 9, "pid": 1}
    path = _write(tmp_path / "l.jsonl", [good, old_bad, good])
    _raises_on(path, 2, "id")  # strict by default
    tolerant = JsonlLedger(path, malformed_tolerance_s=48 * 3600)
    assert tolerant.rows() == [good, good] and tolerant.skipped_lines == [2]
    recent_bad = {"ts": "2099-01-01T00:00:00Z", "event": "start", "id": 9, "pid": 1}
    _write(path, [good, recent_bad])
    with pytest.raises(LedgerRowInvalidError, match="line 2"):
        JsonlLedger(path, malformed_tolerance_s=48 * 3600).rows()


def test_a_complete_final_row_without_its_newline_is_checked_too(tmp_path: Path) -> None:
    path = tmp_path / "l.jsonl"
    path.write_text('{"event":"start","id":"a"}\n{"event":"start","id":7}', encoding="utf-8")
    _raises_on(path, 2, "id")
    path.write_text('{"event":"start","id":"a"}\n{"event":"start","id":', encoding="utf-8")
    assert JsonlLedger(path).rows() == [{"event": "start", "id": "a"}]  # torn: still being appended


# -- review-5 probe R16b: plan and apply with the real ledger ---------------------------------------------------

R019 = f"{CI}/b/r019"
LIVE_BAD = {"ts": "2033-05-18T03:33:20Z", "event": "start", "id": 7, "pid": 4242, "who": "w", "what": "x",
            "where": f"{R019}/sub"}  # fmt: skip


def _ports(fs: FakeFs, ledger: JsonlLedger) -> Ports:
    return Ports(
        fs=fs,
        procs=FakeProcs(alive={4242}),
        docker=FakeDocker(),
        clock=FakeClock(),
        jobs=ledger,
        prs=FakePrs(set()),
        custody=FakeCustody(),
        provenance=FakeProvenance(),
    )


def _fs() -> FakeFs:
    fs = FakeFs(root_free=int(1 * GIB))
    fs.add(f"{CI}/b", 1 * GIB, 5 * DAY)
    fs.add(R019, 1 * GIB, 5 * DAY)
    return fs


def test_r16b_a_live_job_with_an_integer_id_stops_the_plan(tmp_path: Path) -> None:
    path = _write(tmp_path / "jobs.jsonl", [*_job("a", R019, 5 * DAY), LIVE_BAD])
    settings = make_settings(tmp_path, ci_job_roots=[Path(f"{CI}/b")])
    with pytest.raises(LedgerRowInvalidError, match="line 3"):
        Planner(settings, _ports(_fs(), JsonlLedger(path))).build()


def test_r16b_apply_re_reads_the_ledger_and_deletes_nothing(tmp_path: Path) -> None:
    path = _write(tmp_path / "jobs.jsonl", list(_job("a", R019, 5 * DAY)))
    fs = _fs()
    settings = make_settings(tmp_path, ci_job_roots=[Path(f"{CI}/b")])
    ports = _ports(fs, JsonlLedger(path))
    plan = Planner(settings, ports).build()
    assert _paths(plan, Category.CI_JOB) == [R019]
    with path.open("a", encoding="utf-8") as handle:  # the live job appears between plan and apply
        handle.write(json.dumps(LIVE_BAD) + "\n")
    runs, pub = FakeLedger(), FakePublisher()
    manifest = Applier(settings, ports, runs, pub).apply(plan, "r1", 1)
    assert fs.removed == []
    assert {e.outcome for e in manifest.entries} == {Outcome.FAILED}
    assert all("LedgerRowInvalidError" in e.detail and "field 'id'" in e.detail for e in manifest.entries)
    assert runs.rows[-1]["event"] == "end" and runs.rows[-1]["result"] == "exit=1"
    assert 'node_retention_last_run_success{host="node-a"} 0' in pub.files["node_retention_run.prom"]


def test_retention_append_separates_torn_legacy_row_and_preserves_physical_offsets(tmp_path: Path) -> None:
    path = tmp_path / "ledger.jsonl"
    prior = b'{"event":"end","id":"earlier"}\n'
    legacy_fragment = b'{"ts":"2000-01-01T00:00:00Z","event":"start","id":"torn",'
    path.write_bytes(prior + legacy_fragment)
    row = {"event": "end", "id": "retention", "class": "io-light"}
    ledger = JsonlLedger(path, malformed_tolerance_s=48 * 3600)

    ledger.append(row)

    assert path.read_bytes().startswith(prior + legacy_fragment + b"\n")
    assert ledger.rows() == [{"event": "end", "id": "earlier"}, row]
    assert ledger.skipped_lines == [2]
    with pytest.raises(LedgerUnreadableError, match="line 2"):
        JsonlLedger(path).rows()


def test_retention_short_write_leaves_fragment_for_the_next_framed_writer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "ledger.jsonl"
    before = b'{"event":"end","id":"earlier"}\n'
    path.write_bytes(before)
    real_write = os.write
    fragment = b'\n{"ts":"2000-01-01T00:00:00Z","event":"start",'
    calls = 0

    def write_short(fd: int, data: bytes) -> int:
        nonlocal calls
        calls += 1
        assert data.startswith(fragment)
        return real_write(fd, data[: len(fragment)])

    with monkeypatch.context() as patches:
        patches.setattr(os, "write", write_short)
        with pytest.raises(LedgerWriteError, match="short write"):
            JsonlLedger(path).append({"ts": "2000-01-01T00:00:00Z", "event": "start", "id": "torn"})

    assert calls == 1
    assert path.read_bytes() == before + fragment
    with path.open("ab", buffering=0) as stream:
        stream.write(b'\n{"event":"end","id":"next-jra"}\n')

    ledger = JsonlLedger(path, malformed_tolerance_s=48 * 3600)
    assert ledger.rows() == [{"event": "end", "id": "earlier"}, {"event": "end", "id": "next-jra"}]
    assert ledger.skipped_lines == [3]


def test_retention_append_failure_produces_no_success_or_repair_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _write(tmp_path / "ledger.jsonl", [{"event": "end", "id": "earlier"}])
    before = path.read_bytes()
    calls = 0

    def write_full_disk(_fd: int, _data: bytes) -> int:
        nonlocal calls
        calls += 1
        raise OSError(errno.ENOSPC, "No space left on device")

    with monkeypatch.context() as patches:
        patches.setattr(os, "write", write_full_disk)
        with pytest.raises(LedgerWriteError, match="No space left on device"):
            JsonlLedger(path).append({"event": "end", "id": "retention"})

    assert calls == 1
    assert path.read_bytes() == before
