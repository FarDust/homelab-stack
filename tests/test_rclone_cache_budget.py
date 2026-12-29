"""The rclone volume caches fit the GPU node's root disk. Decision record: docs/adr/rclone_cache_disk_budget_adr.md."""

import importlib.util
import json
import re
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
    # Inventory the stock deployment, including optional whole placement constraints.
    default = re.fullmatch(r"\$\{[A-Za-z_][A-Za-z0-9_]*:-(.+)\}", constraint)
    if default is not None:
        constraint = default.group(1)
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
        if name in _parents(volumes):
            continue
        assert options.get("vfs_cache_max_size"), f"{name} has no size cap"
        assert options.get("vfs_cache_min_free_space") == "6G", f"{name} lacks the free-space floor"


def test_optional_parent_placement_uses_the_stock_default_for_cache_inventory() -> None:
    assert _allows("${COMFY_REGION_GPU_PARENT_NODE_CONSTRAINT:-node.labels.gpu.class == high-end}")
    assert not _allows("${COMFY_REGION_GPU_PARENT_NODE_CONSTRAINT:-node.labels.gpu.class == low-end}")
    assert "generation/comfyui_models" in _node_volumes()


def _parents(volumes: dict[str, dict[str, str]]) -> set[str]:
    """Volumes whose remote contains another volume's remote: both use the same cache files."""
    remotes = {name: options["remote"] for name, options in volumes.items()}
    return {a for a in remotes for b in remotes if a != b and remotes[b].startswith(remotes[a] + "/")}


def test_the_caps_together_fit_the_disk() -> None:
    volumes = _node_volumes()
    shared = _parents(volumes)
    caps = {name: _size(options["vfs_cache_max_size"]) for name, options in volumes.items() if name not in shared}
    assert sum(caps.values()) <= TOTAL, caps


def test_the_cleaner_of_a_parent_volume_is_off() -> None:
    volumes = _node_volumes()
    parents = _parents(volumes)
    assert parents == {"generation/comfyui_data"}
    assert all(volumes[name]["vfs_cache_poll_interval"] == "0s" for name in parents)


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


def test_publish_keeps_the_last_result_when_docker_hides_the_plugin_volumes(tmp_path, monkeypatch) -> None:
    tool = _tool()
    options = {"vfs_cache_max_size": "1G"}
    (tmp_path / "docker-plugin.state").write_text(json.dumps([{"name": "models", "fs": "gcs:b/m", "options": options}]))
    textfile = tmp_path / "limits.prom"
    listed = [{"Name": "models", "Driver": "rclone:latest", "Options": options}]
    monkeypatch.setattr(tool, "docker", lambda *args: "models" if args[1] == "ls" else json.dumps(listed))
    tool.publish(tmp_path, textfile)
    before = textfile.read_text()
    assert "last_check_timestamp_seconds " in before
    monkeypatch.setattr(tool, "docker", lambda *_: "")
    with pytest.raises(RuntimeError, match="models"):
        tool.publish(tmp_path, textfile)
    assert textfile.read_text() == before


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


def test_an_unknown_upload_state_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="unknown"):
        _tool().pending_uploads(tmp_path / "missing")
    (tmp_path / "cut").write_text("")
    with pytest.raises(RuntimeError, match="cut"):
        _tool().pending_uploads(tmp_path)


@pytest.mark.parametrize(("user", "dirty", "refusal"), [("", False, None), ("comfy (running)", False, "used by"), ("", True, "upload")])
def test_release_drops_every_mount_only_when_idle_and_uploaded(tmp_path, monkeypatch, user, dirty, refusal) -> None:
    import httpx
    from typer.testing import CliRunner

    tool = _tool()
    state = [{"name": "models", "fs": "gcs:bucket/a/models", "options": {}, "mounts": ["one", "two"]}]
    (tmp_path / "docker-plugin.state").write_text(json.dumps(state))
    meta = tmp_path / "vfsMeta/gcs/bucket/a/models"
    meta.mkdir(parents=True)
    (meta / "file").write_text(json.dumps({"Dirty": dirty}))

    def plugin(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/VolumeDriver.Unmount"
        state[0]["mounts"].remove(json.loads(request.content)["ID"])
        (tmp_path / "docker-plugin.state").write_text(json.dumps(state))
        return httpx.Response(200, json={"Err": ""})

    client = httpx.Client(transport=httpx.MockTransport(plugin), base_url="http://plugin")
    monkeypatch.setattr(tool, "docker", lambda *_: user)
    monkeypatch.setattr(tool, "plugin_client", lambda: client)
    result = CliRunner().invoke(tool.app, ["release", "models", "--cache-dir", str(tmp_path)])
    assert result.exit_code == (1 if refusal else 0), result.output
    assert state[0]["mounts"] == (["one", "two"] if refusal else [])
    assert (refusal or "released 2") in result.output


def test_a_refused_unmount_stops_with_the_plugin_error() -> None:
    import httpx

    answer = httpx.MockTransport(lambda _: httpx.Response(500, json={"Err": "device busy"}))
    with httpx.Client(transport=answer, base_url="http://plugin") as client, pytest.raises(RuntimeError, match="device busy"):
        _tool().unmount(client, "models", "one")
