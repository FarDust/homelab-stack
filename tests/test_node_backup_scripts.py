"""Failure paths of the node backup scripts: a failed step must never publish a success.

Decision record: docs/adr/node_volume_restic_backup_adr.md
"""

from __future__ import annotations

import hashlib
import json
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


def run(tmp_path: Path, script: str, extra: dict[str, str], mode: str = "run") -> subprocess.CompletedProcess[str]:
    env = {**os.environ, **extra}
    command = 'PATH="$(cd "$1" && pwd):$PATH" exec bash "$2" "$3"'
    return subprocess.run(
        [BASH, "-c", command, "_", (tmp_path / "bin").as_posix(), (SCRIPTS / script).as_posix(), mode],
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


def test_the_io_gate_record_follows_the_last_run(dirs: Path) -> None:
    (dirs / "source/vol/data").write_text("x")
    fake(dirs / "bin", "ionice", 'shift; exec "$@"')
    fake(dirs / "bin", "restic", "echo 'snapshot abc123 saved'")

    def backup(avg60: str) -> tuple[int, str]:
        (dirs / "psi").write_text(f"some avg10=0.00 avg60={avg60} avg300=0.00 total=1\n")
        result = run(dirs, "volume-backup.sh", {
            "VB_HOST": "node",
            "VB_SOURCE_ROOT": (dirs / "source").as_posix(),
            "VB_STABLE_ROOT": (dirs / "stable").as_posix(),
            "VB_STATE_DIR": (dirs / "state").as_posix(),
            "VB_SPOOL_DIR": (dirs / "absent").as_posix(),
            "VB_METRICS_FILE": (dirs / "vb.prom").as_posix(),
            "VB_PSI_FILE": (dirs / "psi").as_posix(),
            "VB_PSI_DEADLINE_SECONDS": "0",
            "RESTIC_REPOSITORY": "synthetic",
            "RESTIC_PASSWORD_FILE": (dirs / "password").as_posix(),
        })
        return result.returncode, (dirs / "vb.prom").read_text()

    gate = 'node_volume_backup_last_run_success{host="node",kind="backup",source="io-gate"}'
    success = 'node_volume_backup_last_success_timestamp_seconds{host="node",kind="backup",source="io-gate"}'
    code, metrics = backup("99.00")
    assert code != 0 and f"{gate} 0" in metrics and f"{success} 0\n" in metrics
    code, metrics = backup("1.00")
    assert code == 0 and f"{gate} 1" in metrics and f"{success} 0\n" not in metrics
    code, metrics = backup("99.00")
    assert code != 0 and f"{gate} 0" in metrics and f"{success} 0\n" not in metrics


@pytest.mark.parametrize("script", ["clickhouse-dump.sh", "mongodb-dump.sh"])
def test_dump_metrics_are_readable_by_node_exporter(script: str) -> None:
    source = (SCRIPTS / script).read_text()
    assert 'chmod 0644 "$METRICS_FILE.partial" && mv -f' in source


# -- signed app repository (issue 127): content check against the hashes of the F-Droid index ---------------------------

TAG = "apps-dist_apps_dist_data"
FAKE_RESTIC = r"""
echo "$*" >> "$FAKE_LOG"
case "$1" in
  check|forget) exit 0 ;;
  backup) echo 'snapshot abc123 saved' ;;
  ls) for last in "$@"; do :; done; find "$FAKE_SNAP$last" -type f | sed "s|^$FAKE_SNAP||" ;;
  dump) for last in "$@"; do :; done
        cat "$FAKE_SNAP$last" || exit 1
        case "$last" in *"${FAKE_BREAK:-nothing-breaks}") exit 1 ;; esac ;;
esac
"""


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _snapshot(dirs: Path, count: int = 5) -> Path:
    """A repository as fdroidserver writes it, laid out below the fake snapshot at its path inside the container."""
    repo = dirs / f"snap/source/{TAG}/www/repo"
    repo.mkdir(parents=True)
    versions = {}
    for n in range(count):
        data = f"apk {n}".encode()
        (repo / f"app-{n}.apk").write_bytes(data)
        versions[f"v{n}"] = {"file": {"name": f"/app-{n}.apk", "sha256": _sha(data), "size": len(data)}}
    index = json.dumps({"repo": {"name": "x"}, "packages": {"p": {"versions": versions}}}, indent=1).encode()
    (repo / "index-v2.json").write_bytes(index)
    _write_entry(repo)
    return repo


def _write_entry(repo: Path) -> None:
    index = (repo / "index-v2.json").read_bytes()
    entry = {"timestamp": 1, "index": {"name": "/index-v2.json", "sha256": _sha(index), "size": len(index)}}
    (repo / "entry.json").write_text(json.dumps(entry, indent=1))


def _content_check(dirs: Path, mode: str = "drill", **extra: str) -> tuple[subprocess.CompletedProcess[str], str, str]:
    fake(dirs / "bin", "restic", FAKE_RESTIC)
    fake(dirs / "bin", "ionice", 'shift; exec "$@"')
    (dirs / "work").mkdir(exist_ok=True)
    (dirs / "log").write_text("")
    result = run(dirs, "volume-backup.sh", {
        "VB_HOST": "node",
        "VB_FDROID_TAGS": TAG,
        "VB_WORK_DIR": (dirs / "work").as_posix(),
        "VB_VERIFY_ROOT": (dirs / "verify").as_posix(),
        "VB_STATE_DIR": (dirs / "state").as_posix(),
        "VB_METRICS_FILE": (dirs / "vb.prom").as_posix(),
        "RESTIC_REPOSITORY": "synthetic",
        "RESTIC_PASSWORD_FILE": (dirs / "password").as_posix(),
        "FAKE_SNAP": (dirs / "snap").as_posix(),
        "FAKE_LOG": (dirs / "log").as_posix(),
        **extra,
    }, mode)
    return result, (dirs / "vb.prom").read_text(), (dirs / "log").read_text()


def test_drill_reads_back_every_apk_of_the_index(dirs: Path) -> None:
    _snapshot(dirs)
    result, metrics, log = _content_check(dirs)
    assert result.returncode == 0, result.stdout + result.stderr
    assert f'kind="verify",source="{TAG}"}} 1' in metrics
    assert all(f"/app-{n}.apk" in log for n in range(5))
    assert "5 APKs present, 5 read back" in result.stdout


def _corrupt_apk(repo: Path) -> None:
    (repo / "app-3.apk").write_bytes(b"other bytes")


def _drop_apk(repo: Path) -> None:
    (repo / "app-3.apk").unlink()


def _corrupt_index(repo: Path) -> None:
    (repo / "index-v2.json").write_bytes((repo / "index-v2.json").read_bytes() + b" ")


def _empty_index(repo: Path) -> None:
    (repo / "index-v2.json").write_text('{"packages": {}}')
    _write_entry(repo)


def _apk_without_hash(repo: Path) -> None:
    text = (repo / "index-v2.json").read_text().replace(_sha(b"apk 3"), "none")
    (repo / "index-v2.json").write_text(text)
    _write_entry(repo)


def _no_entry(repo: Path) -> None:
    (repo / "entry.json").unlink()


@pytest.mark.parametrize(
    "damage", [_corrupt_apk, _drop_apk, _corrupt_index, _empty_index, _apk_without_hash, _no_entry]
)
@pytest.mark.parametrize("mode", ["drill", "verify"])
def test_a_damaged_app_repository_fails_and_stops_retention(dirs: Path, damage, mode: str) -> None:
    damage(_snapshot(dirs))
    result, metrics, log = _content_check(dirs, mode, VB_FDROID_SAMPLE="0")
    assert result.returncode != 0, result.stdout
    assert f'kind="verify",source="{TAG}"}} 0' in metrics
    assert "forget" not in log


def test_a_dump_that_fails_after_the_last_byte_is_not_a_match(dirs: Path) -> None:
    _snapshot(dirs)
    result, metrics, _ = _content_check(dirs, FAKE_BREAK="app-2.apk")
    assert result.returncode != 0 and "app-2.apk is unreadable" in result.stdout
    assert f'kind="verify",source="{TAG}"}} 0' in metrics


def test_the_weekly_check_samples_apks_but_finds_every_missing_one(dirs: Path) -> None:
    repo = _snapshot(dirs)
    result, _, log = _content_check(dirs, "verify", VB_FDROID_SAMPLE="2")
    assert result.returncode == 0, result.stdout + result.stderr
    assert log.count(".apk") == 2 and "forget" in log
    for n in range(5):
        path = repo / f"app-{n}.apk"
        data = path.read_bytes()
        path.unlink()
        result, _, _ = _content_check(dirs, "verify", VB_FDROID_SAMPLE="1")
        assert result.returncode != 0 and f"app-{n}.apk is in the index but not in the snapshot" in result.stdout
        path.write_bytes(data)


def test_backup_publishes_the_size_of_each_source(dirs: Path) -> None:
    (dirs / "source/vol/data").write_bytes(b"x" * 300_000)
    result, metrics, _ = _content_check(
        dirs, "run",
        VB_SOURCE_ROOT=(dirs / "source").as_posix(),
        VB_STABLE_ROOT=(dirs / "stable").as_posix(),
        VB_SPOOL_DIR=(dirs / "absent").as_posix(),
        VB_PSI_FILE=(dirs / "absent").as_posix(),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    (line,) = [x for x in metrics.splitlines() if x.startswith("node_volume_backup_source_bytes{")]
    assert 'host="node",source="vol"' in line and int(line.split()[-1]) >= 300_000


# -- sources that left the configuration ---------------------------------------------------------------------------------


def _state(dirs: Path, kind: str, source: str, ok: int = 1) -> None:
    """The files a run leaves behind: last attempt, and an old last success."""
    (dirs / f"state/{kind}.{source}.last").write_text(f"{ok} 1000\n")
    (dirs / f"state/{kind}.{source}.success").write_text("1000\n")


def _run_sources(dirs: Path, mode: str = "run", **extra: str) -> tuple[subprocess.CompletedProcess[str], str]:
    result, metrics, _ = _content_check(dirs, mode, **{
        "VB_SOURCE_ROOT": (dirs / "source").as_posix(),
        "VB_STABLE_ROOT": (dirs / "stable").as_posix(),
        "VB_SPOOL_DIR": (dirs / "spool").as_posix(),
        "VB_SPOOL_TAG": "new-dumps",
        "VB_PSI_FILE": (dirs / "absent").as_posix(),
        "VB_FDROID_TAGS": "",
        **extra,
    })
    return result, metrics


def test_a_source_that_left_the_configuration_leaves_the_metrics(dirs: Path) -> None:
    (dirs / "source/vol/data").write_text("x")
    for kind in ("backup", "verify"):
        _state(dirs, kind, "old-dumps")
    (dirs / "state/old-dumps.bytes").write_text("5\n")
    result, metrics = _run_sources(dirs)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "old-dumps" not in metrics
    assert 'kind="backup",source="vol"} 1' in metrics
    assert 'kind="backup",source="new-dumps"} 1' in metrics
    # Only the published file changes: the record of the old name stays on disk.
    assert (dirs / "state/backup.old-dumps.success").exists()


def test_a_configured_source_that_fails_keeps_its_series(dirs: Path) -> None:
    """An empty volume, a stale dump and failed checks stay visible with their old success time."""
    (dirs / "spool/dump").write_text("x")
    os.utime(dirs / "spool/dump", (1000, 1000))
    _state(dirs, "backup", "vol")
    _state(dirs, "backup", "new-dumps")
    for source in ("vol", "repository", "retention", TAG):
        _state(dirs, "verify", source, ok=0)
    result, metrics = _run_sources(dirs, VB_VERIFY_TAGS="vol", VB_FDROID_TAGS=TAG)
    assert result.returncode != 0
    expected = [("backup", s) for s in ("vol", "new-dumps")]
    expected += [("verify", s) for s in ("vol", "repository", "retention", TAG)]
    for kind, source in expected:
        labels = f'{{host="node",kind="{kind}",source="{source}"}}'
        assert f"node_volume_backup_last_run_success{labels} 0" in metrics
        assert f"node_volume_backup_last_success_timestamp_seconds{labels} 1000" in metrics


@pytest.mark.parametrize("separator", ["\t", "\n", "  "])
def test_tags_match_with_any_separator_the_checks_accept(dirs: Path, separator: str) -> None:
    (dirs / "source/vol/data").write_text("x")
    for source in ("alpha", "beta", "gamma"):
        _state(dirs, "verify", source, ok=0)
    _, metrics = _run_sources(dirs, VB_VERIFY_TAGS=f"alpha{separator}beta")
    assert 'kind="verify",source="alpha"} 0' in metrics and 'kind="verify",source="beta"} 0' in metrics
    assert "gamma" not in metrics


def test_a_closed_io_gate_stays_visible(dirs: Path) -> None:
    (dirs / "psi").write_text("some avg10=99.00 avg60=99.00 avg300=99.00 total=1\n")
    result, metrics = _run_sources(dirs, VB_PSI_FILE=(dirs / "psi").as_posix(), VB_PSI_DEADLINE_SECONDS="0")
    assert result.returncode != 0
    assert 'kind="backup",source="io-gate"} 0' in metrics


def test_no_mounted_source_hides_no_backup_series(dirs: Path) -> None:
    """Without any mount the script cannot tell a removed source from a broken service."""
    (dirs / "source/vol").rmdir()
    _state(dirs, "backup", "vol")
    result, metrics = _run_sources(dirs)
    assert result.returncode != 0
    assert 'kind="backup",source="vol"} 1' in metrics
