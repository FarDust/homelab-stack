"""Dark private CPU worker deployment and asset preflight contract."""

import hashlib
import json
import os
from pathlib import Path
import re

import pytest
import yaml

from stacks.vision.configs.comfyui import region_cpu_preflight


ROOT = Path(__file__).resolve().parents[1]
STACK = yaml.safe_load((ROOT / "stacks/vision/generation.yml").read_text(encoding="utf-8"))
SERVICE = STACK["services"]["comfy-region-cpu"]


def test_worker_is_dark_and_has_only_private_encrypted_overlay() -> None:
    assert SERVICE["deploy"]["mode"] == "global"
    assert "replicas" not in SERVICE["deploy"]
    assert "COMFY_REGION_WORKER_URL=${COMFY_REGION_WORKER_URL:-}" in STACK["services"]["comfy-gpu"]["environment"]
    assert SERVICE["networks"] == ["comfy-region-internal"]
    assert "traefik.swarm.network=traefik" in STACK["services"]["comfy-gpu"]["deploy"]["labels"]
    assert STACK["networks"]["comfy-region-internal"] == {
        "driver": "overlay",
        "internal": True,
        "attachable": False,
        "driver_opts": {"encrypted": "true"},
    }
    consumers = [name for name, service in STACK["services"].items() if "comfy-region-internal" in service["networks"]]
    assert consumers == ["comfy-gpu", "comfy-region-cpu"]
    assert SERVICE["deploy"]["labels"] == ["traefik.enable=false"]
    assert "ports" not in SERVICE
    assert "network_mode" not in SERVICE


def test_worker_native_core_is_pinned_cpu_only_and_offline() -> None:
    image = STACK["x-comfy-native-image"]
    assert STACK["services"]["comfy-gpu"]["image"] == image["parent"]
    assert image["parent"] == "${COMFY_REGION_GPU_PARENT_IMAGE:-" + image["registry"] + "}"
    assert SERVICE["image"] == image["local-config"]
    assert re.fullmatch(r".+@sha256:[0-9a-f]{64}", image["registry"])
    assert re.fullmatch(r"sha256:[0-9a-f]{64}", image["local-config"])
    assert SERVICE["entrypoint"] == ["python", "-u", "/run/comfy-region-cpu-preflight.py"]
    assert SERVICE["command"] == [
        "--cpu", "--offline", "--disable-all-custom-nodes", "--listen", "0.0.0.0",
        "--port", "8188", "--input-directory", "/stable-diffusion/input",
        "--output-directory", "/stable-diffusion/output",
    ]
    assert "NVIDIA_VISIBLE_DEVICES=void" in SERVICE["environment"]
    assert "CUDA_VISIBLE_DEVICES=" in SERVICE["environment"]
    assert "devices" not in SERVICE
    assert "http://127.0.0.1:8188/queue" in SERVICE["healthcheck"]["test"][3]
    assert SERVICE["configs"] == [{
        "source": "vision-generation_comfy_region_cpu_preflight",
        "target": "/run/comfy-region-cpu-preflight.py",
        "mode": 0o444,
    }]


def test_private_input_output_and_exact_model_storage_are_isolated() -> None:
    for name in ("comfy_region_cpu_models", "comfy_region_cpu_input", "comfy_region_cpu_output"):
        assert STACK["volumes"][name] == {"driver": "local"}
        for service_name, service in STACK["services"].items():
            if service_name != "comfy-region-cpu":
                assert all(
                    (mount.split(":")[0] if isinstance(mount, str) else mount.get("source")) != name
                    for mount in service.get("volumes", [])
                )
    assert SERVICE["volumes"] == [
        "comfy_region_cpu_models:/stable-diffusion/models:ro",
        "comfy_region_cpu_input:/stable-diffusion/input",
        "comfy_region_cpu_output:/stable-diffusion/output",
        {"type": "tmpfs", "target": "/stable-diffusion/user", "tmpfs": {"size": 67108864}},
    ]
    assert region_cpu_preflight.REQUIRED_MODELS == {
        "checkpoints/sam3.1_multiplex_fp16.safetensors": 1_745_546_848,
        "text_encoders/qwen3.5_08b_bf16_2fc06364.safetensors": 1_746_942_600,
    }


def test_only_stable_heavy_avx_workers_are_eligible() -> None:
    qualification_record = {
        "local_config": STACK["x-comfy-native-image"]["local-config"],
        "required_models": region_cpu_preflight.REQUIRED_MODELS,
    }
    serialized = json.dumps(qualification_record, sort_keys=True, separators=(",", ":")).encode()
    qualification = hashlib.sha256(serialized).hexdigest()
    assert SERVICE["deploy"]["placement"] == {
        "constraints": [
            "node.role == worker", "node.labels.AVX == true",
            "node.labels.load.tier == heavy", "node.labels.node.ephemeral != true",
            "node.labels.site.name != roaming",
            "node.id == ${COMFY_REGION_CPU_NODE_ID:-unqualified}",
            f"node.labels.comfy.region.cpu.qualification == {qualification}",
        ],
    }
    assert SERVICE["deploy"]["resources"]["reservations"] == {
        "cpus": "2", "memory": "10G",
    }


def test_model_preflight_requires_both_exact_file_sizes(tmp_path, monkeypatch) -> None:
    # Small test fixtures characterize the check without allocating model-sized files.
    monkeypatch.setattr(region_cpu_preflight, "REQUIRED_MODELS", {"a/model": 3, "b/model": 4})
    with pytest.raises(RuntimeError, match="unavailable: a/model"):
        region_cpu_preflight.validate_models(tmp_path)
    for subdir in ("a", "b"):
        (tmp_path / subdir).mkdir()
    (tmp_path / "a/model").write_bytes(b"abc")
    (tmp_path / "b/model").write_bytes(b"bad")
    with pytest.raises(RuntimeError, match="size mismatch: b/model"):
        region_cpu_preflight.validate_models(tmp_path)
    (tmp_path / "b/model").write_bytes(b"good")
    region_cpu_preflight.validate_models(tmp_path)
    (tmp_path / "extra").write_bytes(b"other model")
    with pytest.raises(RuntimeError, match="unexpected object in private CPU model volume: extra"):
        region_cpu_preflight.validate_models(tmp_path)


def test_model_preflight_rejects_hardlink(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(region_cpu_preflight, "REQUIRED_MODELS", {"model": 3})
    root = tmp_path / "models"
    root.mkdir()
    outside = tmp_path / "outside-model"
    outside.write_bytes(b"abc")
    model = root / "model"
    os.link(outside, model)
    with pytest.raises(RuntimeError, match="hardlinked: model"):
        region_cpu_preflight.validate_models(root)


def test_model_preflight_rejects_symlink(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(region_cpu_preflight, "REQUIRED_MODELS", {"model": 3})
    root = tmp_path / "models"
    root.mkdir()
    outside = tmp_path / "outside-model"
    outside.write_bytes(b"abc")
    model = root / "model"
    try:
        model.symlink_to(outside)
    except OSError as error:
        pytest.skip(f"symlink unavailable on this platform: {error}")
    with pytest.raises(RuntimeError, match="aliased: model"):
        region_cpu_preflight.validate_models(root)
