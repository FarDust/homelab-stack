"""Full swap alone does not refuse a job; returning pages, short headroom and OOM order do matter."""

import hashlib
import os
import subprocess
from pathlib import Path

import pytest

GATE_PREIMAGE_SHA256 = "28f1c6cd8b883fc96f2b319a824f6fdaa8f6441983b5f400340d2e8ecfa7b542"
GATE_SHA256 = "b5c92134487f5c1cf4760d15099c63fd20f89fd3eacec4f989333420e06630cb"
SHIM_PREIMAGE_SHA256 = "488ba87531bcd482cc8d8bfa3ca2305629408b3abc4bea178a092c3f5f4770b4"
SHIM_SHA256 = "7d5cad418704956cf203914c8cfa55185f401bd4b5148f329b34c4b59ccfb968"
PATCHES = Path(__file__).resolve().parents[4] / "host-config/ci-job-admission"

needs_candidate = pytest.mark.skipif("TEST_CI_COLD_SWAP_GATE" not in os.environ, reason="requires captured Linux gate candidate")
needs_preimages = pytest.mark.skipif("TEST_CI_COLD_SWAP_PREIMAGES" not in os.environ, reason="requires the reviewed private preimages")

# Every host signal is stubbed: 24 MB SwapFree, calm pressure, ample headroom, no other job.
STUBS = """source "$TEST_GATE"
psi10() { if [ "$1" = memory ]; then echo "${T_MEM_PSI:-0}"; else echo 0; fi; }
swapout_pages_5s() { echo "${T_SWAPOUT:-0}"; }
swapin_pages_5s() { [ "${T_SWAPIN:-0}" != FAIL ] || return 1; echo sampled >> "$TEST_SWAPIN_LOG"; echo "${T_SWAPIN:-0}"; }
headroom_kb() { echo "${T_HEADROOM_KB:-7340032}"; }
swap_free_kb() { echo "${T_SWAP_FREE_KB:-24576}"; }
shm_used_kb() { echo 100; }
shm_avail_kb() { echo 20000000; }
psi_full10() { echo 0; }
swap_await_ms() { echo 0; }
shadow_signals() { echo '"shadow":false'; }
_lanes_room() { return 0; }
lanes_ledger() { printf '%s %s\\n' "$1" "${5:-}" >> "$TEST_LEDGER"; }
LANES_ADMIT_WAIT_S=0 LANES_WHO=fixture
"""


def admit(tmp_path: Path, tail: str = "", **signals: str) -> tuple[subprocess.CompletedProcess, list[str], bool]:
    ledger, sampled = tmp_path / "events", tmp_path / "swapin"
    env = os.environ | signals | {
        "TEST_GATE": os.environ["TEST_CI_COLD_SWAP_GATE"],
        "TEST_LEDGER": str(ledger), "TEST_SWAPIN_LOG": str(sampled), "TEST_JOB": str(tmp_path),
    }
    script = STUBS + 'lanes_admit cpu-heavy fixture "$TEST_JOB" 1\nstatus=$?\n' + tail + 'exit "$status"\n'
    result = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True)
    rows = ledger.read_text().splitlines() if ledger.exists() else []
    return result, rows, sampled.exists()


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@needs_preimages
@pytest.mark.parametrize("name,patch,before,after", [
    ("gate-lib.sh", "cold-swap-pressure.patch", GATE_PREIMAGE_SHA256, GATE_SHA256),
    ("docker", "docker-shim-oom-score.patch", SHIM_PREIMAGE_SHA256, SHIM_SHA256),
])
def test_patch_reproduces_reviewed_bytes(tmp_path: Path, name: str, patch: str, before: str, after: str) -> None:
    target = tmp_path / name
    target.write_bytes((Path(os.environ["TEST_CI_COLD_SWAP_PREIMAGES"]) / name).read_bytes())
    assert digest(target) == before
    subprocess.run(["git", "apply", "--unidiff-zero", str(PATCHES / patch)], cwd=tmp_path, check=True)
    assert digest(target) == after


def test_patch_removes_the_hard_floor_and_keeps_the_headroom_margin() -> None:
    added = [line[1:] for line in (PATCHES / "cold-swap-pressure.patch").read_text().splitlines()
             if line.startswith("+") and not line.startswith("+++")]
    assert not any("LANES_HARD_MIN_SWAP_FREE_KB" in line for line in added)
    assert any(line.startswith("LANES_COLD_SWAP_HEADROOM_KB=${LANES_COLD_SWAP_HEADROOM_KB:-3145728}") for line in added)
    assert any(line.startswith("LANES_MAX_SWAPIN_PAGES=${LANES_MAX_SWAPIN_PAGES:-1280}") for line in added)


def test_container_shim_raises_oom_score() -> None:
    patch = (PATCHES / "docker-shim-oom-score.patch").read_text()
    assert '--oom-score-adj "${LANES_OOM_SCORE_ADJ:-500}"' in patch


@needs_candidate
def test_candidate_is_the_reviewed_one() -> None:
    assert digest(Path(os.environ["TEST_CI_COLD_SWAP_GATE"])) == GATE_SHA256


@needs_candidate
@pytest.mark.parametrize("swap_free_kb", ["0", "24576", "1048576"])
def test_full_but_idle_swap_is_admitted(tmp_path: Path, swap_free_kb: str) -> None:
    result, rows, sampled = admit(tmp_path, T_SWAP_FREE_KB=swap_free_kb)
    assert result.returncode == 0, result.stderr
    assert sampled
    assert [row.split()[0] for row in rows] == ["start"]
    assert '"swapin_pages_5s":0' in rows[0]


@needs_candidate
def test_swap_with_room_is_not_sampled_for_swap_in(tmp_path: Path) -> None:
    result, rows, sampled = admit(tmp_path, T_SWAP_FREE_KB="8388608")
    assert result.returncode == 0, result.stderr
    assert not sampled
    assert rows[0].startswith("start")


@needs_candidate
@pytest.mark.parametrize("signals,reason", [
    ({"T_SWAPIN": "1280"}, "swap-in 1280 pages"),
    ({"T_HEADROOM_KB": "5000000"}, "headroom 4882 MB < job 2560 MB + 3072 MB"),
    ({"T_MEM_PSI": "10"}, "memory PSI some avg10 10"),
    ({"T_SWAPOUT": "1280"}, "swap-out 1280 pages"),
])
def test_real_pressure_still_refuses(tmp_path: Path, signals: dict[str, str], reason: str) -> None:
    result, rows, _ = admit(tmp_path, **signals)
    assert result.returncode == 1
    assert reason in result.stderr
    assert [row.split()[0] for row in rows] == ["refused"]


@needs_candidate
def test_unreadable_swap_in_is_an_error_without_start(tmp_path: Path) -> None:
    result, rows, _ = admit(tmp_path, T_SWAPIN="FAIL")
    assert result.returncode == 3
    assert "cannot read the swap-in counter" in result.stderr
    assert rows == []


@needs_candidate
def test_job_children_inherit_the_oom_score(tmp_path: Path) -> None:
    result, _, _ = admit(tmp_path, tail="bash -c 'cat /proc/self/oom_score_adj'\n")
    assert result.returncode == 0, result.stderr
    assert result.stdout.split()[-1] == "500"


@needs_candidate
def test_higher_oom_score_is_never_lowered(tmp_path: Path) -> None:
    result, _, _ = admit(tmp_path, tail="cat /proc/$$/oom_score_adj\n", LANES_OOM_SCORE_ADJ="0")
    assert result.returncode == 0, result.stderr
    assert result.stdout.split()[-1] == str(int(Path("/proc/self/oom_score_adj").read_text()))
