from pathlib import Path

import pytest

from manager_admission_guard.adapters.procfs import ProcfsError, ProcfsSignals, parse_psi_some_avg60

PSI = "some avg10=96.88 avg60=97.24 avg300=97.18 total=1\nfull avg10=0.00 avg60=0.00 avg300=0.00 total=0\n"


def test_reads_signals(tmp_path: Path):
    (tmp_path / "pressure").mkdir()
    (tmp_path / "pressure" / "cpu").write_text(PSI)
    (tmp_path / "pressure" / "memory").write_text(PSI.replace("97.24", "57.86"))
    (tmp_path / "meminfo").write_text("MemTotal: 16 kB\nSwapFree:          200 kB\n")
    reading = ProcfsSignals(tmp_path).read()
    assert (reading.cpu_some_avg60, reading.memory_some_avg60, reading.swap_free_bytes) == (97.24, 57.86, 204800)


def test_missing_some_line_fails():
    with pytest.raises(ProcfsError, match="no 'some' line"):
        parse_psi_some_avg60("full avg10=0 avg60=0 avg300=0 total=0\n", "pressure/cpu")


def test_missing_swapfree_fails(tmp_path: Path):
    (tmp_path / "pressure").mkdir()
    (tmp_path / "pressure" / "cpu").write_text(PSI)
    (tmp_path / "pressure" / "memory").write_text(PSI)
    (tmp_path / "meminfo").write_text("MemTotal: 16 kB\n")
    with pytest.raises(ProcfsError, match="SwapFree"):
        ProcfsSignals(tmp_path).read()


def test_missing_file_fails(tmp_path: Path):
    with pytest.raises(ProcfsError, match="unreadable"):
        ProcfsSignals(tmp_path).read()
