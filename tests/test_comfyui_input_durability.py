"""ComfyUI input persistence; see docs/adr/comfyui_input_durability_adr.md."""

from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]
STACK = yaml.safe_load((ROOT / "stacks/vision/generation.yml").read_text(encoding="utf-8"))
SERVICE = STACK["services"]["comfy-gpu"]


def test_inputs_use_one_writable_durable_mount() -> None:
    assert [
        mount for mount in SERVICE["volumes"]
        if isinstance(mount, str) and mount.split(":")[1] == "/stable-diffusion/input"
    ] == ["comfyui_input:/stable-diffusion/input"]
    assert STACK["volumes"]["comfyui_input"] == {"driver": "local"}
    assert "--input-directory" not in SERVICE["command"]


def test_input_volume_is_scoped_to_comfy_gpu_only() -> None:
    for name, service in STACK["services"].items():
        if name == "comfy-gpu":
            continue
        for mount in service.get("volumes", []):
            source = mount.get("source") if isinstance(mount, dict) else mount.split(":")[0]
            assert source != "comfyui_input"


def test_existing_input_consumer_contract_remains() -> None:
    assert "comfyui_output:/stable-diffusion/output" in SERVICE["volumes"]
    assert "comfyui_config:/stable-diffusion/user" in SERVICE["volumes"]
    assert "comfyui_models:/stable-diffusion/models" in SERVICE["volumes"]
    assert SERVICE["networks"] == ["traefik", "comfy-region-internal"]
    assert SERVICE["deploy"]["replicas"] == 1
    assert SERVICE["deploy"]["placement"]["constraints"] == [
        "node.labels.gpu == true",
        "node.labels.gpu.class == high-end",
        "${COMFY_REGION_GPU_PARENT_NODE_CONSTRAINT:-node.labels.gpu.class == high-end}",
        "${COMFY_REGION_GPU_PARENT_QUALIFICATION_CONSTRAINT:-node.labels.gpu.class == high-end}",
    ]
