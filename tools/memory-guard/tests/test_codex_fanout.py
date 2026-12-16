"""Codex process fan-out condition (docs/adr/memory_guard_adr.md, addendum 2026-12-16, 0.7.0)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from memory_guard.adapters.process_tree import count_descendants
from memory_guard.adapters.state_file import JsonStateStore
from memory_guard.application.check import CheckMemory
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
    assert TH.breached(HEALTHY, usage(150))[Condition.CODEX_FANOUT] is False
    assert TH.breached(HEALTHY, usage(151))[Condition.CODEX_FANOUT] is True


def test_node_bytes_limit_is_strictly_above_8_gib() -> None:
    assert TH.breached(HEALTHY, usage(10, 8.0))[Condition.CODEX_FANOUT] is False
    assert TH.breached(HEALTHY, ProcessTreeUsage(1, 10, 8 * GIB + 1))[Condition.CODEX_FANOUT] is True


def test_no_reading_is_not_a_breach() -> None:
    assert TH.breached(HEALTHY, None)[Condition.CODEX_FANOUT] is False
    assert TH.breached(HEALTHY)[Condition.CODEX_FANOUT] is False


# --- process tree -------------------------------------------------------------------------------------------------


def test_descendants_are_counted_across_levels_and_roots_excluded() -> None:
    rows = [
        (1, 0, "explorer.exe"),
        (10, 1, "codex.exe"),
        (11, 10, "node.exe"),
        (12, 11, "conhost.exe"),
        (13, 12, "node.exe"),
        (20, 1, "codex.exe"),  # a second root
        (21, 20, "node.exe"),
        (30, 1, "node.exe"),  # not under codex
    ]
    result = count_descendants(rows, "codex.exe", lambda pid: GIB)
    assert result == ProcessTreeUsage(roots=2, descendants=4, node_private_bytes=3 * GIB, unreadable=0)


def test_nested_codex_root_is_not_its_own_descendant() -> None:
    rows = [(10, 1, "codex.exe"), (11, 10, "codex.exe"), (12, 11, "node.exe")]
    result = count_descendants(rows, "codex.exe", lambda pid: GIB)
    assert result == ProcessTreeUsage(roots=2, descendants=1, node_private_bytes=GIB, unreadable=0)


def test_unreadable_node_processes_are_counted_not_hidden() -> None:
    rows = [(10, 1, "codex.exe"), (11, 10, "node.exe"), (12, 10, "node.exe")]
    result = count_descendants(rows, "codex.exe", lambda pid: GIB if pid == 11 else None)
    assert result == ProcessTreeUsage(1, 2, GIB, unreadable=1)


def test_absent_codex_returns_none() -> None:
    assert count_descendants([(1, 0, "node.exe")], "codex.exe", lambda pid: GIB) is None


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
    assert build_check(Settings())._codex_tree is not None
    monkeypatch.setenv("MEMORY_GUARD_CODEX_FANOUT_ENABLED", "false")
    assert build_check(Settings())._codex_tree is None
