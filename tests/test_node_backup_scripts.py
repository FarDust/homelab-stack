"""Failure paths of the node backup scripts: a failed step must never publish a success.

Decision record: docs/adr/node_volume_restic_backup_adr.md
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).parents[1] / "stacks/main/configs/backup"
BASH = shutil.which("bash")

pytestmark = pytest.mark.skipif(BASH is None, reason="bash is required")


def fake(bin_dir: Path, name: str, body: str) -> None:
    path = bin_dir / name
    path.write_bytes(f"#!/bin/sh\n{body}\n".encode())
    path.chmod(0o755)


def run(tmp_path: Path, script: str, extra: dict[str, str]) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, **extra}
    command = 'PATH="$(cd "$1" && pwd):$PATH" exec bash "$2" run'
    return subprocess.run(
        [BASH, "-c", command, "_", (tmp_path / "bin").as_posix(), (SCRIPTS / script).as_posix()],
        env=env, capture_output=True, text=True, timeout=60, check=False,
    )


@pytest.fixture
def dirs(tmp_path: Path) -> Path:
    for name in ("bin", "spool", "source/vol", "stable", "state"):
        (tmp_path / name).mkdir(parents=True)
    (tmp_path / "password").write_bytes(b"synthetic\n")
    return tmp_path


@pytest.mark.parametrize("failing", ["system.tables", "SHOW CREATE", "FORMAT Native"])
def test_clickhouse_failure_keeps_previous_dump(dirs: Path, failing: str) -> None:
    previous = dirs / "spool/clickhouse"
    previous.mkdir()
    (previous / "marker").write_text("previous")
    fake(dirs / "bin", "clickhouse-client", f'''
case "$*" in *"{failing}"*) exit 1 ;; esac
case "$*" in *system.tables*) printf 'default\\tt\\tMergeTree\\n' ;; *) echo row ;; esac''')
    fake(dirs / "bin", "clickhouse-local", "cat >/dev/null; echo 1")
    result = run(dirs, "clickhouse-dump.sh", {
        "CD_SPOOL_DIR": (dirs / "spool").as_posix(),
        "CD_METRICS_FILE": (dirs / "ch.prom").as_posix(),
        "CD_PASSWORD_FILE": (dirs / "password").as_posix(),
        "CLICKHOUSE_HOST": "db", "CLICKHOUSE_USER": "user",
    })
    assert result.returncode != 0, result.stdout
    assert (previous / "marker").read_text() == "previous"
    assert "clickhouse_dump_last_run_success 0" in (dirs / "ch.prom").read_text()


def test_mongodb_failure_returns_to_the_caller(dirs: Path) -> None:
    fake(dirs / "bin", "mongodump", "exit 1")
    result = run(dirs, "mongodb-dump.sh", {
        "MD_SPOOL_DIR": (dirs / "spool").as_posix(),
        "MD_METRICS_FILE": (dirs / "md.prom").as_posix(),
        "MD_PASSWORD_FILE": (dirs / "password").as_posix(),
        "MD_HOST": "db", "MD_USERNAME": "user",
    })
    assert result.returncode != 0
    assert "mongodb_dump_last_run_success 0" in (dirs / "md.prom").read_text()
    # serve mode survives a failed dump only if run_dump returns instead of exiting the shell.
    source = (SCRIPTS / "mongodb-dump.sh").read_text()
    body = source.split("run_dump() {", 1)[1].split("\n}\n", 1)[0]
    assert "exit 1" not in body


def test_unreadable_quiesced_volume_is_not_a_success(dirs: Path) -> None:
    (dirs / "source/vol/data").write_text("x")
    fake(dirs / "bin", "cp", "exit 1")
    fake(dirs / "bin", "sleep", "exit 0")
    fake(dirs / "bin", "ionice", 'shift; exec "$@"')
    fake(dirs / "bin", "restic", "echo 'snapshot abc123 saved'")
    result = run(dirs, "volume-backup.sh", {
        "VB_HOST": "node",
        "VB_SOURCE_ROOT": (dirs / "source").as_posix(),
        "VB_STABLE_ROOT": (dirs / "stable").as_posix(),
        "VB_STATE_DIR": (dirs / "state").as_posix(),
        "VB_SPOOL_DIR": (dirs / "absent").as_posix(),
        "VB_METRICS_FILE": (dirs / "vb.prom").as_posix(),
        "VB_PSI_FILE": (dirs / "absent").as_posix(),
        "VB_QUIESCE_SOURCES": "vol",
        "RESTIC_REPOSITORY": "synthetic",
        "RESTIC_PASSWORD_FILE": (dirs / "password").as_posix(),
    })
    assert result.returncode != 0, result.stdout
    assert 'kind="backup",source="vol"} 0' in (dirs / "vb.prom").read_text()


@pytest.mark.parametrize("script", ["clickhouse-dump.sh", "mongodb-dump.sh"])
def test_dump_metrics_are_readable_by_node_exporter(script: str) -> None:
    source = (SCRIPTS / script).read_text()
    assert 'chmod 0644 "$METRICS_FILE.partial" && mv -f' in source
