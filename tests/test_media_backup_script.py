"""Failure paths of the media backup script: a failed step must never publish a success.

Decision record: docs/adr/node_media_restic_backup_adr.md
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / "stacks/main/configs/backup/media-backup.sh"
BASH = shutil.which("bash")

pytestmark = pytest.mark.skipif(BASH is None, reason="bash is required")


def fake(bin_dir: Path, name: str, body: str) -> None:
    path = bin_dir / name
    path.write_bytes(f"#!/bin/sh\n{body}\n".encode())
    path.chmod(0o755)


@pytest.fixture
def dirs(tmp_path: Path) -> Path:
    for name in ("bin", "source", "state", "verify"):
        (tmp_path / name).mkdir()
    (tmp_path / "source/movie.mkv").write_text("x")
    (tmp_path / "password").write_bytes(b"synthetic\n")
    fake(tmp_path / "bin", "nc", "exit 0")
    fake(tmp_path / "bin", "sleep", "exit 0")
    fake(tmp_path / "bin", "nice", 'shift 2; exec "$@"')
    fake(tmp_path / "bin", "ionice", 'shift; exec "$@"')
    return tmp_path


def run(dirs: Path, mode: str, restic: str, extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    fake(dirs / "bin", "restic", restic)
    env = {
        **os.environ,
        "MB_HOST": "node",
        "MB_SOURCE": (dirs / "source").as_posix(),
        "MB_STATE_DIR": (dirs / "state").as_posix(),
        "MB_METRICS_FILE": (dirs / "mb.prom").as_posix(),
        "MB_PSI_FILE": (dirs / "absent").as_posix(),
        "MB_VERIFY_ROOT": (dirs / "verify").as_posix(),
        "TMPDIR": (dirs / "tmp").as_posix(),
        "RESTIC_REPOSITORY": "synthetic",
        "RESTIC_PASSWORD_FILE": (dirs / "password").as_posix(),
        **(extra or {}),
    }
    command = 'PATH="$(cd "$1" && pwd):$PATH" exec bash "$2" "$3"'
    return subprocess.run(
        [BASH, "-c", command, "_", (dirs / "bin").as_posix(), SCRIPT.as_posix(), mode],
        env=env, capture_output=True, text=True, timeout=60, check=False,
    )


def metrics(dirs: Path) -> str:
    return (dirs / "mb.prom").read_text()


def test_complete_backup_is_recorded_as_success(dirs: Path) -> None:
    result = run(dirs, "run", 'case "$1" in cat) exit 0 ;; esac; echo "snapshot abc123 saved"')
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'last_run_success{host="node",kind="backup"} 1' in metrics(dirs)
    assert 'last_run_partial{host="node",kind="backup"} 0' in metrics(dirs)


def test_unreadable_files_make_a_partial_snapshot_not_a_success(dirs: Path) -> None:
    result = run(dirs, "run", 'case "$1" in cat) exit 0 ;; esac; echo "snapshot abc123 saved"; exit 3')
    assert result.returncode != 0
    assert 'last_run_success{host="node",kind="backup"} 0' in metrics(dirs)
    assert 'last_run_partial{host="node",kind="backup"} 1' in metrics(dirs)


def test_exit_zero_without_snapshot_id_is_a_failure(dirs: Path) -> None:
    result = run(dirs, "run", 'case "$1" in cat) exit 0 ;; esac; echo done')
    assert result.returncode != 0
    assert 'last_run_success{host="node",kind="backup"} 0' in metrics(dirs)


def test_missing_repository_is_an_error_not_an_initialisation(dirs: Path) -> None:
    result = run(dirs, "run", 'case "$1" in cat) exit 1 ;; init) echo INIT >&2 ;; esac; exit 0')
    assert result.returncode != 0
    assert "INIT" not in result.stderr
    assert 'last_run_success{host="node",kind="backup"} 0' in metrics(dirs)


def test_empty_source_is_never_a_snapshot(dirs: Path) -> None:
    (dirs / "source/movie.mkv").unlink()
    result = run(dirs, "run", 'case "$1" in cat) exit 0 ;; esac; echo "snapshot abc123 saved"')
    assert result.returncode != 0
    assert 'last_run_success{host="node",kind="backup"} 0' in metrics(dirs)


def test_check_failure_is_recorded(dirs: Path) -> None:
    result = run(dirs, "check", 'case "$1" in cat) exit 0 ;; check) echo broken; exit 1 ;; esac')
    assert result.returncode != 0
    assert 'last_run_success{host="node",kind="check"} 0' in metrics(dirs)


def test_check_never_reads_all_data() -> None:
    source = SCRIPT.read_text()
    assert "--read-data" not in source.replace("--read-data would", "")
    for forbidden in ("forget", "prune", "rm -rf /source"):
        assert forbidden not in source.replace("no forget or prune here", "")


def test_restore_failure_is_recorded(dirs: Path) -> None:
    listing = "-rw-r--r-- 0 0 5000 2020-01-01 00:00:00 /source/old.nfo"
    result = run(dirs, "restore", f'''case "$1" in cat) exit 0 ;; ls) echo "{listing}" ;; restore) exit 1 ;; esac''')
    assert result.returncode != 0
    assert 'last_run_success{host="node",kind="restore"} 0' in metrics(dirs)


def test_restore_checksum_mismatch_is_a_failure(dirs: Path) -> None:
    old = dirs / "source/old.nfo"
    old.write_text("source content")
    listing = f"-rw-r--r-- 0 0 5000 2020-01-01 00:00:00 {old.as_posix()}"
    verify = (dirs / "verify").as_posix()
    result = run(dirs, "restore", f'''case "$1" in cat) exit 0 ;; ls) echo "{listing}" ;;
restore) mkdir -p "{verify}/restore$(dirname "{old.as_posix()}")"; echo different > "{verify}/restore{old.as_posix()}" ;; esac''')
    assert result.returncode != 0, result.stdout
    assert 'last_run_success{host="node",kind="restore"} 0' in metrics(dirs)


def test_restore_checksum_match_is_a_success(dirs: Path) -> None:
    old = dirs / "source/old.nfo"
    old.write_text("source content")
    listing = f"-rw-r--r-- 0 0 5000 2020-01-01 00:00:00 {old.as_posix()}"
    verify = (dirs / "verify").as_posix()
    result = run(dirs, "restore", f'''case "$1" in cat) exit 0 ;; ls) echo "{listing}" ;;
restore) mkdir -p "{verify}/restore$(dirname "{old.as_posix()}")"; cp "{old.as_posix()}" "{verify}/restore{old.as_posix()}" ;; esac''')
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'last_run_success{host="node",kind="restore"} 1' in metrics(dirs)


def test_metrics_are_readable_by_node_exporter() -> None:
    assert 'chmod 0644 "$tmp" && mv -f' in SCRIPT.read_text()


def test_tmpdir_is_created_and_required(dirs: Path) -> None:
    result = run(dirs, "run", 'case "$1" in cat) exit 0 ;; esac; echo "snapshot abc123 saved"')
    assert result.returncode == 0, result.stdout + result.stderr
    assert (dirs / "tmp").is_dir()
    env = {k: v for k, v in os.environ.items() if k != "TMPDIR"}
    missing = subprocess.run([BASH, SCRIPT.as_posix(), "run"], env={**env, "MB_HOST": "node", "RESTIC_REPOSITORY": "x",
                             "RESTIC_PASSWORD_FILE": (dirs / "password").as_posix()}, capture_output=True, text=True, timeout=30, check=False)
    assert missing.returncode != 0


def test_upload_is_rate_limited(dirs: Path) -> None:
    result = run(dirs, "run", 'case "$1" in cat) exit 0 ;; backup) echo "ARGS $*" ;; esac; echo "snapshot abc123 saved"')
    assert "--limit-upload 24576" in result.stdout
    assert "--read-concurrency 1" in result.stdout
