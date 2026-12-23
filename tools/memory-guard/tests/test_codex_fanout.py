"""Codex process fan-out condition (docs/adr/memory_guard_adr.md, addendum 2026-12-16, 0.7.0)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest

from memory_guard.adapters import process_tree
from memory_guard.adapters.state_file import JsonStateStore
from memory_guard.application.check import CheckMemory
from memory_guard.domain.errors import ProbeError
from memory_guard.domain.models import GIB, Condition, MemorySample, ProcessTreeUsage, ProcessUsage, Thresholds

T0 = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
TH = Thresholds(8 * GIB, GIB, 2, timedelta(minutes=30))
HEALTHY = MemorySample(30 * GIB, 78 * GIB, 5 * GIB, GIB, 31 * GIB)


def usage(descendants: int = 10, node_gb: float = 1.0) -> ProcessTreeUsage:
    return ProcessTreeUsage(1, descendants, int(node_gb * GIB))


class Tree:
    def __init__(self, *readings: ProcessTreeUsage | None) -> None:
        self.readings = list(readings)

    def usage(self) -> ProcessTreeUsage | None:
        return self.readings.pop(0)


class Probe:
    def sample(self) -> MemorySample:
        return HEALTHY


class Procs:
    def top_by_private_bytes(self, limit: int):
        return [ProcessUsage(1, "p.exe", GIB)], 0


class Sink:
    def __init__(self) -> None:
        self.sent: list[str] = []

    def send(self, text: str) -> None:
        self.sent.append(text)


class Clock:
    def now(self) -> datetime:
        return T0


def run(tmp_path: Path, sink: Sink, tree: Tree | None):
    return CheckMemory(
        Probe(), Procs(), sink, JsonStateStore(tmp_path / "s.json"), Clock(), TH, "host", codex_tree=tree
    )()


# --- limits -----------------------------------------------------------------------------------------------------


def test_descendant_limit_is_strictly_above_150() -> None:
    assert TH.codex_breached(usage(150)) is False
    assert TH.codex_breached(usage(151)) is True


def test_node_bytes_limit_is_strictly_above_8_gib() -> None:
    assert TH.codex_breached(usage(10, 8.0)) is False
    assert TH.codex_breached(ProcessTreeUsage(1, 10, 8 * GIB + 1)) is True


def test_no_codex_is_within_the_limit_and_no_probe_has_no_verdict() -> None:
    assert TH.codex_breached(None) is False
    assert TH.breached(HEALTHY)[Condition.CODEX_FANOUT] is None


def test_unreadable_processes_leave_the_verdict_open_only_below_the_limits() -> None:
    assert TH.codex_breached(ProcessTreeUsage(1, 10, GIB, unreadable=1)) is None
    assert TH.codex_breached(ProcessTreeUsage(1, 151, GIB, unreadable=1)) is True


# --- process tree -------------------------------------------------------------------------------------------------


class Proc:
    """The psutil.Process surface the probe uses; `private` may be an exception to raise."""

    def __init__(self, pid: int, ppid: int, name: str | Exception, private: int | Exception = GIB) -> None:
        self.pid, self.parent_pid, self._name, self._private = pid, ppid, name, private
        self.gone = False
        self.table: list[Proc] = []

    def name(self) -> str:
        if isinstance(self._name, Exception):
            raise self._name
        return self._name

    def children(self, recursive: bool = False) -> list[Proc]:
        if self.gone:
            raise psutil.NoSuchProcess(self.pid)
        direct = [p for p in self.table if p.parent_pid == self.pid]
        return direct + [c for p in direct for c in p.children(recursive=True)] if recursive else direct

    def memory_info(self) -> SimpleNamespace:
        if isinstance(self._private, Exception):
            raise self._private
        return SimpleNamespace(private=self._private)


def read(monkeypatch: pytest.MonkeyPatch, *rows: Proc) -> ProcessTreeUsage | None:
    for row in rows:
        row.table = list(rows)
    monkeypatch.setattr(process_tree.psutil, "process_iter", lambda: iter(rows))
    return process_tree.PsutilProcessTreeProbe("Codex.exe").usage()


def test_descendants_are_counted_across_levels_and_roots_excluded(monkeypatch: pytest.MonkeyPatch) -> None:
    result = read(
        monkeypatch,
        Proc(1, 0, "explorer.exe"),
        Proc(10, 1, "codex.exe"),
        Proc(11, 10, "node.exe"),
        Proc(12, 11, "conhost.exe"),
        Proc(13, 12, "node.exe"),
        Proc(20, 1, "codex.exe"),  # a second root
        Proc(21, 20, "node.exe"),
        Proc(30, 1, "node.exe"),  # not under codex
    )
    assert result == ProcessTreeUsage(roots=2, descendants=4, node_private_bytes=3 * GIB, unreadable=0)


def test_nested_codex_root_is_not_its_own_descendant(monkeypatch: pytest.MonkeyPatch) -> None:
    result = read(monkeypatch, Proc(10, 1, "codex.exe"), Proc(11, 10, "codex.exe"), Proc(12, 11, "node.exe"))
    assert result == ProcessTreeUsage(roots=2, descendants=1, node_private_bytes=GIB, unreadable=0)


def test_unreadable_node_processes_are_counted_not_hidden(monkeypatch: pytest.MonkeyPatch) -> None:
    denied = Proc(12, 10, "node.exe", psutil.AccessDenied(12))
    result = read(monkeypatch, Proc(10, 1, "codex.exe"), Proc(11, 10, "node.exe"), denied)
    assert result == ProcessTreeUsage(1, 2, GIB, unreadable=1)


def test_a_descendant_with_an_unreadable_name_counts_as_unreadable(monkeypatch: pytest.MonkeyPatch) -> None:
    result = read(monkeypatch, Proc(10, 1, "codex.exe"), Proc(11, 10, psutil.AccessDenied(11)))
    assert result == ProcessTreeUsage(1, 1, 0, unreadable=1)


def test_processes_that_exit_during_the_read_do_not_abort_it(monkeypatch: pytest.MonkeyPatch) -> None:
    gone_root = Proc(20, 1, "codex.exe")
    gone_root.gone = True
    result = read(
        monkeypatch,
        Proc(5, 1, psutil.NoSuchProcess(5)),
        Proc(6, 1, psutil.AccessDenied(6)),
        Proc(10, 1, "codex.exe"),
        gone_root,
        Proc(11, 10, "node.exe"),
        Proc(12, 10, "node.exe", psutil.NoSuchProcess(12)),
    )
    assert result == ProcessTreeUsage(roots=2, descendants=2, node_private_bytes=GIB, unreadable=0)


def test_absent_codex_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
    assert read(monkeypatch, Proc(1, 0, "node.exe")) is None


def test_an_unreadable_process_table_is_a_probe_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken() -> None:
        raise OSError("snapshot failed")

    monkeypatch.setattr(process_tree.psutil, "process_iter", broken)
    with pytest.raises(ProbeError, match="snapshot failed"):
        process_tree.PsutilProcessTreeProbe().usage()


# --- the alert ------------------------------------------------------------------------------------------------------


def test_alert_after_two_samples_names_counts_limits_and_remedy(tmp_path: Path) -> None:
    sink = Sink()
    assert run(tmp_path, sink, Tree(usage(642, 22.4))).alerted == ()
    result = run(tmp_path, sink, Tree(usage(642, 22.4)))
    assert result.alerted == (Condition.CODEX_FANOUT,)
    text = sink.sent[0]
    assert "low Codex process fan-out" in text
    assert "642 descendants (limit 150)" in text
    assert "22.40 GiB (limit 8.00 GiB)" in text
    assert "archive idle threads" in text


def test_recovery_is_announced_and_state_resets(tmp_path: Path) -> None:
    sink = Sink()
    for reading in (usage(642), usage(642), usage(20)):
        result = run(tmp_path, sink, Tree(reading))
    assert result.recovered == (Condition.CODEX_FANOUT,)
    assert "recovered Codex process fan-out" in sink.sent[-1]


def test_probe_off_never_alerts(tmp_path: Path) -> None:
    sink = Sink()
    for _ in range(3):
        run(tmp_path, sink, None)
    assert sink.sent == []


@pytest.mark.parametrize("silent", [None, Tree(ProcessTreeUsage(1, 5, GIB, unreadable=3))], ids=["off", "unreadable"])
def test_a_run_without_a_verdict_does_not_announce_recovery(tmp_path: Path, silent: Tree | None) -> None:
    sink = Sink()
    for _ in range(2):
        run(tmp_path, sink, Tree(usage(642)))
    assert run(tmp_path, sink, silent).recovered == ()
    assert len(sink.sent) == 1
    state = JsonStateStore(tmp_path / "s.json").load().conditions[Condition.CODEX_FANOUT]
    assert state.active and state.consecutive == 2


def test_a_failed_probe_still_sends_the_memory_alert_and_fails_the_run(tmp_path: Path) -> None:
    class Broken:
        def usage(self) -> ProcessTreeUsage | None:
            raise ProbeError("cannot read the process table")

    class LowMemory:
        def sample(self) -> MemorySample:
            return MemorySample(77 * GIB, 78 * GIB, 5 * GIB, GIB, 31 * GIB)

    sink = Sink()
    for _ in range(2):
        with pytest.raises(ProbeError, match="process table"):
            store = JsonStateStore(tmp_path / "s.json")
            CheckMemory(LowMemory(), Procs(), sink, store, Clock(), TH, "host", codex_tree=Broken())()
    assert len(sink.sent) == 1 and "low free virtual memory" in sink.sent[0]


def test_old_state_file_without_the_row_still_loads(tmp_path: Path) -> None:
    row = {"consecutive": 0, "active": False, "last_alert": None, "reference": None}
    (tmp_path / "s.json").write_text(
        json.dumps({"free_virtual": row, "free_ram": row, "nonpaged_pool": row}), encoding="utf-8"
    )
    state = JsonStateStore(tmp_path / "s.json").load()
    assert state.conditions[Condition.CODEX_FANOUT].consecutive == 0


def test_a_missing_required_row_is_still_malformed(tmp_path: Path) -> None:
    from memory_guard.domain.errors import StateError

    (tmp_path / "s.json").write_text(json.dumps({"free_ram": {}}), encoding="utf-8")
    with pytest.raises(StateError):
        JsonStateStore(tmp_path / "s.json").load()


def test_settings_default_on_and_kill_switch(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from memory_guard.composition import build_check
    from memory_guard.config import Settings

    monkeypatch.setenv("MEMORY_GUARD_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("MEMORY_GUARD_ALERT_COMMAND", "echo|{message}")
    check = build_check(Settings())
    assert check._codex_tree is not None
    assert (check._t.max_codex_descendants, check._t.max_codex_node_bytes) == (150, 8 * GIB)
    monkeypatch.setenv("MEMORY_GUARD_CODEX_FANOUT_ENABLED", "false")
    assert build_check(Settings())._codex_tree is None
