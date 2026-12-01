"""Regression tests for stacks/main/configs/maintenance/image-retention.sh against a recording fake docker.

Decision record: docs/adr/deploy_source_binding_and_image_retention_adr.md. The 2026-12-01 incident: images
pulled by digest only (MinIO, MLflow) were deleted as dangling while their services were stopped.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path

ROOT = Path(__file__).parents[1]
SCRIPT = ROOT / "stacks/main/configs/maintenance/image-retention.sh"

D = {name: "sha256:" + (ch * 64) for name, ch in zip("abcdefgh", "abcdef01")}

FAKE_DOCKER = r'''#!/usr/bin/env python3
import json, os, sys
state = json.load(open(os.environ["FAKE_STATE"]))
with open(os.environ["FAKE_LOG"], "a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\n")
a = sys.argv[1:]
def out(lines):
    sys.stdout.write("".join(l + "\n" for l in lines))
if a[:2] == ["node", "ls"]:
    sys.exit(0 if state["manager"] else 1)
if a[:3] == ["service", "ls", "-q"]:
    if state.get("services_fail"):
        sys.exit(1)
    out(sorted(state["services"]))
elif a[:2] == ["service", "inspect"]:
    out([state["services"][a[2]]])
elif a[:2] == ["image", "ls"] and "--digests" in a:
    out(state["images"])
elif a[:2] == ["image", "ls"]:
    out(state["tags"])
elif a[:2] == ["image", "inspect"]:
    sys.exit(0 if a[2] in state["present"] else 1)
elif a[:2] == ["image", "rm"]:
    sys.exit(1 if a[2] in state.get("in_use", []) else 0)
'''


def _run(tmp_path: Path, state: dict, mode: str = "full") -> tuple[subprocess.CompletedProcess, list[list[str]]]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "docker"
    fake.write_text(FAKE_DOCKER)
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    (tmp_path / "state.json").write_text(json.dumps(state))
    env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}", FAKE_STATE=str(tmp_path / "state.json"),
               FAKE_LOG=str(tmp_path / "log"), RETAIN_PER_REPO="2")
    proc = subprocess.run(["sh", str(SCRIPT), mode], env=env, capture_output=True, text=True, check=False)
    calls = [json.loads(line) for line in (tmp_path / "log").read_text().splitlines()]
    return proc, calls


def _tags(calls: list[list[str]]) -> list[str]:
    return [c[2] for c in calls if c[:1] == ["tag"]]


def _state(manager: bool) -> dict:
    repo = "registry.example/app"
    return {
        "manager": manager,
        "services": {"s1": f"cgr.dev/chainguard/minio:latest@{D['a']}", "s2": f"{repo}:1.0@{D['e']}",
                     "s3": "docker:cli"},
        # newest first, as docker image ls prints them
        "images": [f"{repo} {D['b']}", f"{repo} {D['c']}", f"{repo} {D['d']}", f"{repo} {D['e']}",
                   f"cgr.dev/chainguard/minio {D['a']}", "<none> <none>"],
        "present": [f"cgr.dev/chainguard/minio@{D['a']}", f"{repo}@{D['b']}", f"{repo}@{D['c']}",
                    f"{repo}@{D['d']}", f"{repo}@{D['e']}"],
        "tags": [f"{repo}:retained-{'f' * 12}", f"{repo}:1.0", f"{repo}:retained-{'beef' * 3}"],
        "in_use": [f"{repo}:retained-{'beef' * 3}"],
    }


def test_manager_retains_spec_digests_and_newest_per_repo_before_pruning(tmp_path: Path) -> None:
    proc, calls = _run(tmp_path, _state(manager=True))
    assert proc.returncode == 0, proc.stderr
    tags = _tags(calls)
    assert "cgr.dev/chainguard/minio:retained-aaaaaaaaaaaa" in tags  # spec digest (incident: MinIO, MLflow)
    assert "registry.example/app:retained-eeeeeeeeeeee" in tags  # old version still referenced by a spec
    assert "registry.example/app:retained-bbbbbbbbbbbb" in tags  # newest two of the repository
    assert "registry.example/app:retained-cccccccccccc" in tags
    assert "registry.example/app:retained-dddddddddddd" not in tags  # third newest, no spec: prunable
    prune_at = calls.index(["system", "prune", "-f", "--filter", "until=72h"])
    assert all(calls.index(c) < prune_at for c in calls if c[:1] == ["tag"])
    assert ["builder", "prune", "-af"] in calls


def test_stale_retained_tags_are_released_and_in_use_ones_do_not_abort(tmp_path: Path) -> None:
    proc, calls = _run(tmp_path, _state(manager=True))
    assert proc.returncode == 0, proc.stderr
    assert ["image", "rm", f"registry.example/app:retained-{'f' * 12}"] in calls
    assert ["image", "rm", f"registry.example/app:retained-{'beef' * 3}"] in calls
    assert "kept registry.example/app:retained-beefbeefbeef (in use)" in proc.stdout


def test_worker_without_specs_keeps_newest_per_repo(tmp_path: Path) -> None:
    proc, calls = _run(tmp_path, _state(manager=False))
    assert proc.returncode == 0, proc.stderr
    assert not any(c[:1] == ["service"] for c in calls)
    assert sorted(_tags(calls)) == [
        "cgr.dev/chainguard/minio:retained-aaaaaaaaaaaa",
        "registry.example/app:retained-bbbbbbbbbbbb",
        "registry.example/app:retained-cccccccccccc",
    ]


def test_retain_mode_never_prunes(tmp_path: Path) -> None:
    proc, calls = _run(tmp_path, _state(manager=True), mode="retain")
    assert proc.returncode == 0, proc.stderr
    assert _tags(calls)
    assert not any("prune" in c for c in calls)


def test_absent_images_are_not_tagged_and_bad_mode_is_rejected(tmp_path: Path) -> None:
    state = _state(manager=True)
    state["present"] = []
    proc, calls = _run(tmp_path, state)
    assert proc.returncode == 0 and _tags(calls) == []
    proc2 = subprocess.run(["sh", str(SCRIPT), "all"], capture_output=True, text=True, check=False)
    assert proc2.returncode == 2


def test_manager_that_cannot_list_services_prunes_nothing(tmp_path: Path) -> None:
    state = _state(manager=True)
    state["services_fail"] = True
    proc, calls = _run(tmp_path, state)
    assert proc.returncode == 1
    assert not any("prune" in c for c in calls)


def test_no_image_prune_can_reach_tagged_images() -> None:
    # builder prune -a removes build cache, not images; image and system prunes must stay dangling-only.
    commands = [ln for ln in SCRIPT.read_text().splitlines() if not ln.lstrip().startswith("#")]
    assert any("system prune" in ln for ln in commands)
    for line in commands:
        if "system prune" in line or "image prune" in line:
            assert " -a" not in line and "--all" not in line and "-fa" not in line
