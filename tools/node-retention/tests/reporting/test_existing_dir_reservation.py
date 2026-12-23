"""Pre-staging a job does not reserve its subsequent tmpfs growth."""

import hashlib
import os
import subprocess
import tarfile
from pathlib import Path

import pytest

EXPECTED_GATE_SHA256 = "28f1c6cd8b883fc96f2b319a824f6fdaa8f6441983b5f400340d2e8ecfa7b542"
PREIMAGE_SHA256 = "d5311133881442ae89a7e9b75319e63b17c79d4765f7018fb3694025d36b4ffd"
INTERMEDIATE_SHA256 = "36778a1d75095ca7c8b358a39199acece8869d1f115cda156f3c98a745fe6d3d"


def verified_gate() -> Path:
    path = Path(os.environ["TEST_CI_ADMISSION_GATE"])
    if hashlib.sha256(path.read_bytes()).hexdigest() != EXPECTED_GATE_SHA256:
        raise ValueError("admission gate hash differs from reviewed candidate")
    return path


def require_preimage(data: bytes) -> None:
    if hashlib.sha256(data).hexdigest() != PREIMAGE_SHA256:
        raise ValueError("admission preimage hash differs from reviewed source")


def test_wrong_gate_is_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gate = tmp_path / "other-gate"
    gate.write_text("not the reviewed helper")
    monkeypatch.setenv("TEST_CI_ADMISSION_GATE", str(gate))
    with pytest.raises(ValueError, match="hash differs"):
        verified_gate()


def test_wrong_preimage_is_rejected() -> None:
    with pytest.raises(ValueError, match="preimage hash differs"):
        require_preimage(b"unreviewed source")


@pytest.mark.skipif("TEST_CI_ADMISSION_PREIMAGE" not in os.environ, reason="requires the reviewed private preimage")
def test_published_patches_reproduce_reviewed_gate(tmp_path: Path) -> None:
    repo = Path(__file__).resolve().parents[4]
    original = Path(os.environ["TEST_CI_ADMISSION_PREIMAGE"]).read_bytes()
    require_preimage(original)
    gate = tmp_path / "gate-lib.sh"
    gate.write_bytes(original)
    patch_dir = repo / "host-config/ci-job-admission"
    reordered = subprocess.run(["git", "apply", "--unidiff-zero", str(patch_dir / "fail-closed-tmpfs-read.patch")],
                               cwd=tmp_path, capture_output=True)
    assert reordered.returncode != 0
    assert gate.read_bytes() == original
    for name, expected in (("check-existing-dir-reservation.patch", INTERMEDIATE_SHA256),
                           ("fail-closed-tmpfs-read.patch", EXPECTED_GATE_SHA256)):
        subprocess.run(["git", "apply", "--unidiff-zero", str(patch_dir / name)], cwd=tmp_path, check=True)
        assert hashlib.sha256(gate.read_bytes()).hexdigest() == expected


def test_preextracted_job_is_refused_over_budget(tmp_path: Path) -> None:
    repo = Path(__file__).resolve().parents[4]
    patch = (repo / "host-config/ci-job-admission/check-existing-dir-reservation.patch").read_text()
    lines = patch.splitlines()
    old = next(line[1:] for line in lines if line.startswith("-    ["))
    new = next(line[1:] for line in lines if line.startswith("+    ["))
    content = tmp_path / "source.txt"
    content.write_text("source already staged")
    archive = tmp_path / "source.tar"
    with tarfile.open(archive, "w") as target:
        target.add(content, arcname="source.txt")
    job = tmp_path / "job"
    job.mkdir()
    with tarfile.open(archive) as source:
        source.extractall(job, filter="data")
    assert (job / "source.txt").is_file()
    shell = '''where="$TEST_WHERE"; class=cpu-heavy; why=''
LANES_SHM_NEW_KB=100; LANES_SHM_BUDGET_KB=1000
shm_used_kb() { echo 950; }
''' + "\n" + new + '\nprintf "%s" "$why"\n'
    env = os.environ | {"TEST_WHERE": str(job)}
    result = subprocess.run(["bash", "-c", shell], env=env, capture_output=True, text=True, check=True)
    assert "> budget" in result.stdout
    old_result = subprocess.run(["bash", "-c", shell.replace(new, old)], env=env, capture_output=True, text=True)
    assert old_result.stdout == ""
    within_budget = subprocess.run(["bash", "-c", shell.replace("echo 950", "echo 800")],
                                   env=env, capture_output=True, text=True, check=True)
    assert within_budget.stdout == ""


@pytest.mark.skipif("TEST_CI_ADMISSION_GATE" not in os.environ, reason="requires captured Linux gate candidate")
def test_captured_gate_refuses_preextracted_job_without_start(tmp_path: Path) -> None:
    verified_gate()
    job = tmp_path / "job"
    job.mkdir()
    (job / "extracted-source.txt").write_text("source")
    ledger = tmp_path / "events"
    shell = '''source "$TEST_CI_ADMISSION_GATE"
psi10() { echo 0; }
swapout_pages_5s() { echo 0; }
headroom_kb() { echo 20000000; }
swap_free_kb() { echo 20000000; }
shm_used_kb() { echo 950; }
shm_avail_kb() { echo 20000000; }
psi_full10() { echo 0; }
swap_await_ms() { echo 0; }
shadow_signals() { echo '"shadow":false'; }
_lanes_room() { return 0; }
lanes_ledger() { printf '%s\\n' "$1" >> "$TEST_LEDGER"; }
LANES_SHM_NEW_KB=100 LANES_SHM_BUDGET_KB=1000 LANES_ADMIT_WAIT_S=0 LANES_WHO=fixture
if lanes_admit cpu-heavy fixture "$TEST_JOB" 1; then exit 2; fi
'''
    env = os.environ | {"TEST_JOB": str(job), "TEST_LEDGER": str(ledger)}
    result = subprocess.run(["bash", "-c", shell], env=env, capture_output=True, text=True, check=True)
    assert "> budget" in result.stderr
    assert ledger.read_text().splitlines() == ["refused"]


@pytest.mark.skipif("TEST_CI_ADMISSION_GATE" not in os.environ, reason="requires captured Linux gate candidate")
@pytest.mark.parametrize("usage", ["", "abc", "08", "9999999999999999999", "FAIL"])
def test_invalid_usage_is_explicit_error_without_start(tmp_path: Path, usage: str) -> None:
    verified_gate()
    ledger = tmp_path / "events"
    shell = '''source "$TEST_CI_ADMISSION_GATE"
psi10() { echo 0; }
swapout_pages_5s() { echo 0; }
headroom_kb() { echo 20000000; }
swap_free_kb() { echo 20000000; }
shm_used_kb() { [ "$TEST_USAGE" != FAIL ] || return 1; printf '%s' "$TEST_USAGE"; }
lanes_ledger() { printf '%s\\n' "$1" >> "$TEST_LEDGER"; }
set +e
lanes_admit cpu-heavy fixture "$TEST_JOB" 1
status=$?
set -e
[ "$status" -eq 3 ]
'''
    env = os.environ | {"TEST_JOB": str(tmp_path), "TEST_LEDGER": str(ledger), "TEST_USAGE": usage}
    result = subprocess.run(["bash", "-c", shell], env=env, capture_output=True, text=True, check=True)
    assert "cannot read tmpfs usage" in result.stderr
    assert not ledger.exists()


@pytest.mark.skipif("TEST_CI_ADMISSION_GATE" not in os.environ, reason="requires captured Linux gate candidate")
def test_df_failure_with_numeric_output_is_not_success(tmp_path: Path) -> None:
    verified_gate()
    ledger = tmp_path / "events"
    shell = '''source "$TEST_CI_ADMISSION_GATE"
psi10() { echo 0; }
swapout_pages_5s() { echo 0; }
headroom_kb() { echo 20000000; }
swap_free_kb() { echo 20000000; }
df() { printf 'Filesystem Blocks Used Available Capacity Mounted\\nfs 1000 100 900 10%% /dev/shm\\n'; return 1; }
lanes_ledger() { printf '%s\\n' "$1" >> "$TEST_LEDGER"; }
set +e
lanes_admit cpu-heavy fixture "$TEST_JOB" 1
status=$?
set -e
[ "$status" -eq 3 ]
'''
    env = os.environ | {"TEST_JOB": str(tmp_path), "TEST_LEDGER": str(ledger)}
    result = subprocess.run(["bash", "-c", shell], env=env, capture_output=True, text=True, check=True)
    assert "cannot read tmpfs usage" in result.stderr
    assert not ledger.exists()
