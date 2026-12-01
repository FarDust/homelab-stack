from pathlib import Path
from types import SimpleNamespace

import pytest

from node_retention.adapters import pressure_window as adapter
from node_retention.domain.pressure_window import PressureUnknown


def test_read_numbers_requires_exact_single_values(tmp_path: Path):
    p = tmp_path / "vmstat"
    p.write_text("pswpin 12\npswpout 34\n", encoding="ascii")
    assert adapter._read_numbers(p, {"pswpin", "pswpout"}) == {"pswpin": 12, "pswpout": 34}
    p.write_text("pswpin 12\npswpin 13\npswpout 34\n", encoding="ascii")
    with pytest.raises(PressureUnknown):
        adapter._read_numbers(p, {"pswpin", "pswpout"})
    p.write_text("pswpin 12\n", encoding="ascii")
    with pytest.raises(PressureUnknown):
        adapter._read_numbers(p, {"pswpin", "pswpout"})


@pytest.mark.parametrize("content", ["some avg10=nan\n", "some avg10=101\n", "full avg10=0\n", "some avg10=1 avg10=2\n"])
def test_psi_invalid_is_unknown(tmp_path: Path, content: str):
    p = tmp_path / "psi"
    p.write_text(content, encoding="ascii")
    with pytest.raises(PressureUnknown):
        adapter._psi(p, "some")


def test_missing_disk_is_unknown(monkeypatch):
    monkeypatch.setattr(adapter, "_read_numbers", lambda *a: {"pswpin": 1, "pswpout": 2})
    monkeypatch.setattr(adapter.psutil, "disk_io_counters", lambda **kw: {})
    with pytest.raises(PressureUnknown):
        adapter._counters({"dm-1"})


def test_disk_counters_are_read_without_psutil_reset_masking(monkeypatch):
    seen = {}
    monkeypatch.setattr(adapter, "_read_numbers", lambda *a: {"pswpin": 1, "pswpout": 2})
    def counters(**kw):
        seen.update(kw)
        return {"dm-1": SimpleNamespace(read_count=3, write_count=4, read_time=5, write_time=6)}
    monkeypatch.setattr(adapter.psutil, "disk_io_counters", counters)
    result = adapter._counters({"dm-1"})
    assert seen == {"perdisk": True, "nowrap": False}
    assert result.disks["dm-1"].reads == 3


def test_psi_valid_kernel_record(tmp_path: Path):
    p = tmp_path / "psi"
    p.write_text("some avg10=1.25 avg60=2.00 avg300=3.99 total=400\n", encoding="ascii")
    assert adapter._psi(p, "some") == 1.25


@pytest.mark.parametrize("content", [
    "some avg10=1.00 avg60=2.00 avg300=3.00 total=5 garbage\n",
    "some avg10=1e1 avg60=2.00 avg300=3.00 total=5\n",
    "some avg10=1_0 avg60=2.00 avg300=3.00 total=5\n",
])
def test_malformed_psi_is_unknown(tmp_path: Path, content: str):
    p = tmp_path / "psi"
    p.write_text(content, encoding="ascii")
    with pytest.raises(PressureUnknown):
        adapter._psi(p, "some")


def test_extra_counter_fields_are_unknown(tmp_path: Path):
    p = tmp_path / "vmstat"
    p.write_text("pswpin 1 garbage\npswpout 2\n", encoding="ascii")
    with pytest.raises(PressureUnknown):
        adapter._read_numbers(p, {"pswpin", "pswpout"})


def test_counter_collection_skew_is_unknown(monkeypatch):
    values = iter((1.0, 1.6))
    monkeypatch.setattr(adapter, "monotonic", lambda: next(values))
    monkeypatch.setattr(adapter, "_read_numbers", lambda *a: {"pswpin": 1, "pswpout": 2})
    monkeypatch.setattr(adapter.psutil, "disk_io_counters", lambda **kw: {"dm-1": SimpleNamespace(read_count=1, write_count=1, read_time=1, write_time=1)})
    with pytest.raises(PressureUnknown):
        adapter._counters({"dm-1"})

@pytest.mark.parametrize(("content", "units"), [("pswpin: 1\n", False), ("MemAvailable:: 12 kB\n", True)])
def test_malformed_counter_delimiter_is_unknown(tmp_path: Path, content: str, units: bool):
    p = tmp_path / "counters"
    p.write_text(content, encoding="ascii")
    with pytest.raises(PressureUnknown):
        adapter._read_numbers(p, {"MemAvailable" if units else "pswpin"}, units_kb=units)


def test_stale_final_sample_is_unknown(monkeypatch):
    from node_retention.domain.pressure_window import CounterSnapshot, DiskCounters
    readings = iter((CounterSnapshot(1.0, 1, 2, {"dm-1": DiskCounters(1, 1, 1, 1)}), CounterSnapshot(6.0, 1, 2, {"dm-1": DiskCounters(1, 1, 1, 1)})))
    monkeypatch.setattr(adapter, "_counters", lambda _: next(readings))
    monkeypatch.setattr(adapter, "sleep", lambda _: None)
    monkeypatch.setattr(adapter, "monotonic", lambda: 6.6)
    monkeypatch.setattr(adapter, "_read_numbers", lambda *a, **kw: {"MemAvailable": 10, "SReclaimable": 1, "SwapFree": 2})
    monkeypatch.setattr(adapter, "_psi", lambda *a: 0.0)
    monkeypatch.setattr(adapter.os, "statvfs", lambda _: SimpleNamespace(f_blocks=100, f_bfree=50, f_bavail=50, f_frsize=1024), raising=False)
    with pytest.raises(PressureUnknown, match="stale"):
        adapter.sample_pressure({"dm-1"})
