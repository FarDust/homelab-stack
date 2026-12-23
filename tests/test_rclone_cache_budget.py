"""The rclone volume caches fit the GPU node's root disk. Decision record: docs/adr/rclone_cache_disk_budget_adr.md."""

import importlib.util
import json
from pathlib import Path

import pytest

pytest.importorskip("httpx")
pytest.importorskip("typer")
import yaml

ROOT = Path(__file__).parents[1]
UNITS = {"M": 2**20, "G": 2**30}
TOTAL = 27.5 * 2**30
# Labels of the ephemeral high-end GPU node; a constraint outside this set keeps a service away from it.
NODE = {
    "node.role": "worker", "node.platform.os": "linux", "node.labels.gpu": "true", "node.labels.gpu.class": "high-end",
    "node.labels.gpu.model": "rtx5090", "node.labels.load.tier": "heavy", "node.labels.node.ephemeral": "true",
    "node.labels.site.name": "home", "node.labels.instance.class": "metal",
}  # fmt: skip


def _size(text: str) -> int:
    return int(text[:-1]) * UNITS[text[-1]]


def _allows(constraint: str) -> bool:
    key, operator, value = constraint.split()
    return (NODE.get(key) == value) is (operator == "==")


def _node_volumes() -> dict[str, dict[str, str]]:
    found = {}
    for path in sorted((ROOT / "stacks").glob("*/*.yml")):
        if "driver: rclone" not in path.read_text(encoding="utf-8"):
            continue
        stack = yaml.safe_load(path.read_text(encoding="utf-8"))
        for name, volume in stack["volumes"].items():
            if not volume or volume.get("driver") != "rclone":
                continue
            for service in stack["services"].values():
                mounts = [m.get("source") if isinstance(m, dict) else m.split(":")[0] for m in service.get("volumes", [])]  # tmpfs mounts have no source
                placement = service.get("deploy", {}).get("placement", {})
                if name in mounts and all(_allows(c) for c in placement.get("constraints", [])):
                    found[f"{path.stem}/{name}"] = volume["driver_opts"]
    return found


def test_every_volume_of_the_gpu_node_has_a_cap_and_the_shared_floor() -> None:
    volumes = _node_volumes()
    assert {"generation/comfyui_models", "governance/ollama_data"} <= set(volumes)
    for name, options in volumes.items():
        assert options.get("vfs_cache_max_size"), f"{name} has no size cap"
        assert options.get("vfs_cache_min_free_space") == "6G", f"{name} lacks the free-space floor"


def _parents(volumes: dict[str, dict[str, str]]) -> dict[str, str]:
    """Volumes whose remote contains another volume's remote, with that volume: both use the same cache files."""
    remotes = {name: options["remote"] for name, options in volumes.items()}
    return {a: b for a in remotes for b in remotes if a != b and remotes[b].startswith(remotes[a] + "/")}


def test_the_caps_together_fit_the_disk() -> None:
    volumes = _node_volumes()
    shared = _parents(volumes)
    caps = {name: _size(options["vfs_cache_max_size"]) for name, options in volumes.items() if name not in shared}
    assert sum(caps.values()) <= TOTAL, caps


def test_a_parent_volume_does_not_evict_the_cache_of_its_child() -> None:
    volumes = _node_volumes()
    shared = _parents(volumes)
    assert shared == {"generation/comfyui_data": "generation/comfyui_models"}
    for parent, child in shared.items():
        assert _size(volumes[parent]["vfs_cache_max_size"]) >= _size(volumes[child]["vfs_cache_max_size"])
        assert volumes[parent]["vfs_cache_max_age"] == "8760h"


def test_the_models_cap_holds_the_largest_workflow() -> None:
    assert _size(_node_volumes()["generation/comfyui_models"]["vfs_cache_max_size"]) >= 24.4e9


def _tool():
    spec = importlib.util.spec_from_file_location("limits", ROOT / "scripts/rclone_volume_limits.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _docker(tool, **options: str):
    return tool.DockerVolume(Name="models", Driver="rclone:latest", Options=options)


def test_a_limit_the_plugin_never_applied_is_reported() -> None:
    tool = _tool()
    recorded = _docker(tool, remote="gcs:b/m", vfs_cache_mode="full", vfs_cache_max_size="23G")
    stale = tool.PluginVolume(name="models", options={"vfs_cache_mode": "full"})
    applied = tool.PluginVolume(name="models", options={"vfs-cache-mode": "full", "vfs_cache_max_size": "23G"})
    assert len(tool.differences([recorded], [stale])) == 1
    assert len(tool.differences([recorded], [])) == 1
    assert tool.differences([recorded], [applied]) == {}


def test_metrics_name_each_volume_and_the_check_time() -> None:
    tool = _tool()
    assert 'rclone_volume_limits_mismatch{volume="models"} 1\n' in tool.metrics({"models": "differs"}, 100.4)
    clean = tool.metrics({}, 100.4)
    assert "mismatch{" not in clean
    assert "rclone_volume_limits_last_check_timestamp_seconds 100\n" in clean


def test_only_files_waiting_for_upload_are_pending(tmp_path: Path) -> None:
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub/new.png").write_text(json.dumps({"Dirty": True}))
    (tmp_path / "model").write_text(json.dumps({"Dirty": False}))
    assert _tool().pending_uploads(tmp_path) == [tmp_path / "sub/new.png"]
    assert _tool().pending_uploads(tmp_path / "missing") == []
