"""Regression tests for stacks/main/configs/maintenance/image-retention.sh against a recording fake docker.

Decision record: docs/adr/deploy_source_binding_and_image_retention_adr.md. The 2026-12-01 incident: images
pulled by digest only (MinIO, MLflow) were deleted as dangling while their services were stopped.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
SCRIPT = ROOT / "stacks/main/configs/maintenance/image-retention.sh"

D = {name: "sha256:" + (ch * 64) for name, ch in zip("abcdef", "abcdef")}
D["g"] = "sha256:" + "ab" * 32
REPO = "registry.example/app"
PORT_REPO = "reg.example:5000/tool"
OLD = "2020-01-01T00:00:00.123456789Z"
NEW = "2999-01-01T00:00:00Z"

FAKE_DOCKER = r'''#!/usr/bin/env python3
import json, os, sys
state = json.load(open(os.environ["FAKE_STATE"]))
with open(os.environ["FAKE_LOG"], "a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\n")
a = sys.argv[1:]
fail = state.get("fail", [])
def out(lines):
    sys.stdout.write("".join(l + "\n" for l in lines))
if a[0] in fail:
    sys.exit(1)
if a[0] == "info":
    out(["true" if state["manager"] else "false"])
elif a[:3] == ["service", "ls", "-q"]:
    sys.exit(1) if "service ls" in fail else out(sorted(state["services"]))
elif a[:2] == ["service", "inspect"]:
    if "service inspect" in fail:
        sys.exit(1)
    out([" ".join(state["services"][a[2]])])
elif a[:2] == ["image", "ls"] and "--digests" in a:
    out(state["images"])
elif a[:2] == ["image", "ls"]:
    out(state["tags"])
elif a[:2] == ["image", "inspect"] and "--format" in a:
    out([state["created"].get(a[2], "2020-01-01T00:00:00Z")])
elif a[:2] == ["image", "inspect"]:
    sys.exit(0 if a[2] in state["present"] else 1)
elif a[:2] == ["image", "rm"]:
    sys.exit(1 if a[2] in state.get("in_use", []) else 0)
elif a[:2] == ["system", "prune"] and "system prune" in fail:
    sys.exit(1)
'''


def _verify_file(tmp_path: Path, ok: int | None = 1, age_s: int = 600) -> None:
    """The file node-retention's guard writes on the node; `ok=None` is a release without the gauge."""
    lines = ['node_retention_root_free_bytes{host="n"} 9']
    if ok is not None:
        lines.append(f'node_retention_protected_images_ok{{host="n"}} {ok}')
    lines.append(f'node_retention_last_check_timestamp_seconds{{host="n"}} {int(time.time()) - age_s}')
    (tmp_path / "node_retention.prom").write_text("\n".join(lines) + "\n")


def _run(tmp_path: Path, state: dict, mode: str = "full") -> tuple[subprocess.CompletedProcess, list[list[str]]]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    fake = bin_dir / "docker"
    fake.write_text(FAKE_DOCKER)
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    (tmp_path / "state.json").write_text(json.dumps(state))
    log = tmp_path / "log"
    log.write_text("")
    env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}", FAKE_STATE=str(tmp_path / "state.json"),
               FAKE_LOG=str(log), RETAIN_PER_REPO="2",
               VERIFY_FILE=str(tmp_path / "node_retention.prom"))
    proc = subprocess.run(["sh", str(SCRIPT), mode], env=env, capture_output=True, text=True, check=False)
    return proc, [json.loads(line) for line in log.read_text().splitlines()]


def _tags(calls: list[list[str]]) -> list[str]:
    return [c[2] for c in calls if c[:1] == ["tag"]]


def _rms(calls: list[list[str]]) -> list[str]:
    return [c[2] for c in calls if c[:2] == ["image", "rm"]]


def _state(manager: bool = True) -> dict:
    return {
        "manager": manager,
        "services": {
            "s1": [f"cgr.dev/chainguard/minio:latest@{D['a']}"],
            "s2": [f"{REPO}:1.0@{D['e']}"],  # pinned to an old version
            "s3": [f"{PORT_REPO}@{D['g']}", f"{PORT_REPO}:0.9@{D['f']}"],  # tagless spec + previous spec
            "s4": ["docker:cli"],
        },
        "images": [f"{REPO} {D['b']}", f"{REPO} {D['c']}", f"{REPO} {D['d']}", f"{REPO} {D['e']}",
                   f"cgr.dev/chainguard/minio {D['a']}", f"{PORT_REPO} {D['g']}", f"{PORT_REPO} {D['f']}",
                   "<none> <none>"],
        "present": [f"cgr.dev/chainguard/minio@{D['a']}", f"{REPO}@{D['b']}", f"{REPO}@{D['c']}",
                    f"{REPO}@{D['d']}", f"{REPO}@{D['e']}", f"{PORT_REPO}@{D['g']}", f"{PORT_REPO}@{D['f']}"],
        "tags": [f"{REPO}:retained-{'f' * 12}", f"{REPO}:1.0", f"{REPO}:retained-{'beef' * 3}",
                 f"{REPO}:retained-{'cafe' * 3}"],
        "created": {f"{REPO}:retained-{'f' * 12}": OLD, f"{REPO}:retained-{'beef' * 3}": OLD,
                    f"{REPO}:retained-{'cafe' * 3}": NEW},
        "in_use": [f"{REPO}:retained-{'beef' * 3}"],
    }


def test_manager_retains_spec_previous_spec_and_newest_before_pruning(tmp_path: Path) -> None:
    proc, calls = _run(tmp_path, _state())
    assert proc.returncode == 0, proc.stderr
    tags = _tags(calls)
    assert "cgr.dev/chainguard/minio:retained-aaaaaaaaaaaa" in tags  # spec digest (incident: MinIO, MLflow)
    assert f"{REPO}:retained-eeeeeeeeeeee" in tags  # old version still referenced by a spec
    assert f"{PORT_REPO}:retained-abababababab" in tags  # tagless spec on a registry with a port
    assert f"{PORT_REPO}:retained-ffffffffffff" in tags  # previous spec kept for rollback
    assert f"{REPO}:retained-bbbbbbbbbbbb" in tags and f"{REPO}:retained-cccccccccccc" in tags  # newest two
    assert f"{REPO}:retained-dddddddddddd" not in tags  # third newest, no spec: prunable
    prune_at = calls.index(["system", "prune", "-f", "--filter", "until=72h"])
    assert all(calls.index(c) < prune_at for c in calls if c[:1] == ["tag"])
    assert ["builder", "prune", "-af"] in calls


def test_full_mode_releases_only_old_stale_tags_and_in_use_does_not_abort(tmp_path: Path) -> None:
    proc, calls = _run(tmp_path, _state())
    assert proc.returncode == 0, proc.stderr
    assert f"{REPO}:retained-{'f' * 12}" in _rms(calls)
    assert f"{REPO}:retained-{'cafe' * 3}" not in _rms(calls)  # younger than 72h: kept
    assert f"kept {REPO}:retained-beefbeefbeef (in use)" in proc.stdout


def test_worker_keeps_newest_per_repo_without_reading_specs(tmp_path: Path) -> None:
    proc, calls = _run(tmp_path, _state(manager=False))
    assert proc.returncode == 0, proc.stderr
    assert not any(c[:1] == ["service"] for c in calls)
    assert f"{REPO}:retained-eeeeeeeeeeee" not in _tags(calls)
    assert "cgr.dev/chainguard/minio:retained-aaaaaaaaaaaa" in _tags(calls)


def test_retain_mode_neither_releases_nor_prunes(tmp_path: Path) -> None:
    proc, calls = _run(tmp_path, _state(), mode="retain")
    assert proc.returncode == 0, proc.stderr
    assert _tags(calls)
    assert not _rms(calls)
    assert not any("prune" in c for c in calls)


@pytest.mark.parametrize("failure", ["info", "service ls", "service inspect", "tag"])
def test_any_keep_set_failure_stops_before_release_or_prune(tmp_path: Path, failure: str) -> None:
    state = _state()
    state["fail"] = [failure]
    proc, calls = _run(tmp_path, state)
    assert proc.returncode != 0
    assert not _rms(calls)
    assert not any("prune" in c for c in calls)


def test_failed_system_prune_still_runs_builder_prune_and_reports(tmp_path: Path) -> None:
    state = _state()
    state["fail"] = ["system prune"]
    proc, calls = _run(tmp_path, state)
    assert proc.returncode != 0
    assert ["builder", "prune", "-af"] in calls


def test_absent_images_are_not_tagged_and_bad_mode_is_rejected(tmp_path: Path) -> None:
    state = _state()
    state["present"] = []
    proc, calls = _run(tmp_path, state)
    assert proc.returncode == 0 and _tags(calls) == []
    assert subprocess.run(["sh", str(SCRIPT), "all"], capture_output=True, check=False).returncode == 2


def test_builder_prune_stays_on_the_engine_endpoint() -> None:
    # buildx prune goes through /grpc, which the manager's build refusal plugin denies
    # (docs/adr/manager_build_refusal_adr.md); DOCKER_BUILDKIT=0 keeps /build/prune.
    commands = [ln for ln in SCRIPT.read_text().splitlines() if not ln.lstrip().startswith("#")]
    prunes = [ln for ln in commands if "builder prune" in ln]
    assert prunes and all(ln.lstrip().startswith("DOCKER_BUILDKIT=0 docker builder prune") for ln in prunes)


def test_no_image_or_system_prune_uses_all() -> None:
    # builder prune -a removes build cache, not images; image and system prunes must stay dangling-only.
    commands = [ln for ln in SCRIPT.read_text().splitlines() if not ln.lstrip().startswith("#")]
    assert any("system prune" in ln for ln in commands)
    for line in commands:
        if "system prune" in line or "image prune" in line:
            assert " -a" not in line and "--all" not in line and "-fa" not in line


BUSYBOX_FAKE = """#!/bin/sh
case "$1 $2" in
  "info --format") echo false ;;
  "image ls") case "$*" in
      *--digests*) echo "reg.example:5000/tool sha256:$(printf '%064d' 0)" ;;
      *) echo "reg.example:5000/tool:retained-feedfeedfeed" ;;
    esac ;;
  "image inspect") case "$*" in *--format*) echo "2020-01-01T00:00:00.5Z" ;; *) exit 0 ;; esac ;;
  "image rm") echo "rm $3" >&2 ;;
  *) : ;;
esac
"""


@pytest.mark.skipif(shutil.which("docker") is None, reason="needs docker to run busybox")
def test_runs_under_busybox_like_the_docker_cli_image(tmp_path: Path) -> None:
    (tmp_path / "docker").write_text(BUSYBOX_FAKE)
    (tmp_path / "docker").chmod(0o755)
    shutil.copy(SCRIPT, tmp_path / "image-retention.sh")
    proc = subprocess.run(
        ["docker", "run", "--rm", "--network", "none", "-v", f"{tmp_path}:/w:ro", "-e", "PATH=/w:/bin:/usr/bin",
         "-e", "RELEASE_AFTER_HOURS=08", "busybox:1.37", "sh", "/w/image-retention.sh", "full"],
        capture_output=True, text=True, check=False, timeout=120,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "retained tags: 1" in proc.stdout
    assert "released reg.example:5000/tool:retained-feedfeedfeed" in proc.stdout  # date -d age path under busybox


@pytest.mark.parametrize(
    "answer",
    [{"ok": 0}, {"ok": None}, {"ok": 1, "age_s": 7200}],
    ids=["violated", "gauge missing", "stale"],
)
def test_nothing_is_released_or_pruned_while_protected_images_are_not_verified(tmp_path: Path, answer: dict) -> None:
    """Issue 123: this job prunes on the same node as node-retention, so it needs the same protected-image check."""
    _verify_file(tmp_path, **answer)
    proc, calls = _run(tmp_path, _state())
    assert proc.returncode == 1
    assert "protected images not verified" in proc.stdout
    assert _tags(calls)  # images to keep are still tagged
    assert not _rms(calls) and not any("prune" in c for c in calls)


def test_prunes_run_after_a_fresh_verification_and_never_with_all_images(tmp_path: Path) -> None:
    _verify_file(tmp_path)
    proc, calls = _run(tmp_path, _state())
    assert proc.returncode == 0, proc.stdout + proc.stderr
    system = [c for c in calls if c[:2] == ["system", "prune"]]
    assert system == [["system", "prune", "-f", "--filter", "until=72h"]]  # no -a/--all: tagged images stay


def test_retain_mode_does_not_need_the_verification(tmp_path: Path) -> None:
    _verify_file(tmp_path, ok=0)
    proc, calls = _run(tmp_path, _state(), mode="retain")
    assert proc.returncode == 0 and _tags(calls)


def test_disk_cleanup_mounts_the_verification_read_only() -> None:
    text = (ROOT / "stacks/main/maintenance.yml").read_text()
    service = text[text.index("  disk-cleanup:"):text.index("  vault-sync:")]
    assert "- /var/lib/node_exporter/textfile_collector:/metrics:ro" in service
