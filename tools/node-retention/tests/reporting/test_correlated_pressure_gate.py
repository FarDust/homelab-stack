"""Bind the published admission patch and Linux fixture to the reviewed bytes."""
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

BASELINE = "28f1c6cd8b883fc96f2b319a824f6fdaa8f6441983b5f400340d2e8ecfa7b542"
CANDIDATE = "a227a277606837c2a6b4ac88ed4034c9d77f48e3a640f78582775f7aeee692c8"
ROOT = Path(__file__).resolve().parents[4]
PATCH = ROOT / "host-config/ci-job-admission/correlated-pressure.patch"
FIXTURE = ROOT / "tools/node-retention/tests/fixtures/pressure-gate.sh"


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def apply_patch(source: bytes, directory: Path) -> Path:
    if digest(source) != BASELINE:
        raise ValueError("pressure gate preimage differs")
    target = directory / "gate-lib.sh"
    target.write_bytes(source)
    subprocess.run(["git", "apply", str(PATCH)], cwd=directory, check=True, capture_output=True)
    if digest(target.read_bytes()) != CANDIDATE:
        raise ValueError("published patch does not match reviewed candidate")
    return target


def test_wrong_preimage_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="preimage"):
        apply_patch(b"wrong", tmp_path)


@pytest.mark.skipif("TEST_CI_ADMISSION_GATE" not in os.environ, reason="reviewed private gate preimage required")
def test_published_patch_and_native_integration(tmp_path: Path) -> None:
    if sys.platform != "linux":
        pytest.skip("native Linux gate fixture")
    target = apply_patch(Path(os.environ["TEST_CI_ADMISSION_GATE"]).read_bytes(), tmp_path)
    env = os.environ | {"TEST_PRESSURE_GATE": str(target), "TEST_PRESSURE_PYTHON": sys.executable}
    result = subprocess.run(["bash", str(FIXTURE)], env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "fixture=pass" in result.stdout


@pytest.mark.skipif("TEST_JRA_LEDGER_BIN" not in os.environ, reason="native ledger executable required")
def test_native_refused_row_retains_correlated_observation(tmp_path: Path) -> None:
    path = tmp_path / "ledger.jsonl"
    extra = '"reason":"pressure threshold","correlated_pressure":{"assessment":"refused","reason":"swap-out threshold","window":{"swap_out":1280}}'
    subprocess.run([os.environ["TEST_JRA_LEDGER_BIN"], "append", "--ledger", str(path),
        "--event", "refused", "--class", "cpu-heavy", "--what", "pressure-test", "--where", "/dev/shm",
        "--id", "pressure-test", "--who", "pressure-test", "--host", "test-host", "--pid", str(os.getpid()),
        "--extra-members", extra, "--degrade-invalid"], check=True, capture_output=True)
    row = json.loads(path.read_text())
    assert row["event"] == "refused"
    assert row["correlated_pressure"]["assessment"] == "refused"
    assert row["correlated_pressure"]["window"]["swap_out"] == 1280
