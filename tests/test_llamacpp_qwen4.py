"""Contract tests for the llama.cpp Qwen4 scale-to-zero services.

Decision record: docs/adr/llamacpp_qwen4_abliterated_adr.md.
"""

import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).parents[1]
STACK = ROOT / "stacks/llms/governance.yml"
NAMES = ["llamacpp-qwen4", "llamacpp-qwen4-unsloth"]


def _stack() -> dict:
    """Return the parsed llms-governance stack."""
    return yaml.safe_load(STACK.read_text(encoding="utf-8"))


def _service(name: str) -> dict:
    """Return one service definition."""
    return _stack()["services"][name]


def _labels(name: str) -> dict[str, str]:
    """Return the service deploy labels as a key/value map."""
    pairs = (label.split("=", 1) for label in _service(name)["deploy"]["labels"])
    return {key: value for key, value in pairs}


@pytest.mark.parametrize("name", NAMES)
def test_image_is_the_official_llama_cpp_server_pinned_by_digest(name: str) -> None:
    """The engine is the project's own CUDA server image, pinned by digest."""
    image = _service(name)["image"]
    assert image.startswith("ghcr.io/ggml-org/llama.cpp:server-cuda")
    assert re.search(r"@sha256:[0-9a-f]{64}$", image)


def test_both_services_run_the_same_image() -> None:
    """The comparison changes the weights only, never the engine."""
    assert _service(NAMES[0])["image"] == _service(NAMES[1])["image"]


@pytest.mark.parametrize("name", NAMES)
def test_service_is_declared_at_zero_replicas_for_sablier(name: str) -> None:
    """Sablier owns the live replica count; the compose value is zero."""
    assert _service(name)["deploy"]["replicas"] == 0
    labels = _labels(name)
    assert labels["sablier.enable"] == "true"
    assert labels["sablier.group"] == name


@pytest.mark.parametrize("name", NAMES)
def test_service_is_pinned_to_the_5090_by_labels_not_hostnames(name: str) -> None:
    """Placement uses GPU labels only."""
    constraints = _service(name)["deploy"]["placement"]["constraints"]
    assert "node.labels.gpu.model == rtx5090" in constraints
    assert not any("node.hostname" in item for item in constraints)


@pytest.mark.parametrize("name", NAMES)
def test_ready_means_serving(name: str) -> None:
    """The health check probes /health and ends before the Sablier timeout."""
    check = _service(name)["healthcheck"]
    assert "/health" in " ".join(check["test"])
    assert int(check["start_period"].rstrip("s")) < 600


@pytest.mark.parametrize("name", NAMES)
def test_tool_calling_template_is_enabled(name: str) -> None:
    """--jinja turns on the model's chat template and its tool-call parsing."""
    assert "--jinja" in _service(name)["command"]


@pytest.mark.parametrize("name", NAMES)
def test_no_safety_wrapper_or_extra_limits_on_the_model(name: str) -> None:
    """The model is served as published: no system prompt, grammar or filter flags."""
    flags = " ".join(str(item) for item in _service(name)["command"])
    for forbidden in ("--system-prompt", "--grammar", "--json-schema", "--chat-template-kwargs"):
        assert forbidden not in flags


@pytest.mark.parametrize("name", NAMES)
def test_wake_router_keeps_sablier_and_reads_never_wake(name: str) -> None:
    """Writes cross the Sablier middleware; GET and HEAD do not."""
    labels = _labels(name)
    host = f"Host(`{name}.${{LOCAL_DOMAIN}}`)"
    wake = f"traefik.http.routers.{name}"
    read = f"{wake}-read"
    assert labels[f"{wake}.rule"] == host
    assert labels[f"{wake}.middlewares"] == f"load-{name}"
    assert labels[f"{read}.rule"] == f"{host} && (Method(`GET`) || Method(`HEAD`))"
    assert f"{read}.middlewares" not in labels
    assert int(labels[f"{read}.priority"]) > int(labels[f"{wake}.priority"])


@pytest.mark.parametrize("name", NAMES)
def test_sablier_session_outlasts_the_cold_start(name: str) -> None:
    """The blocking timeout covers the health check start period."""
    labels = _labels(name)
    start = int(_service(name)["healthcheck"]["start_period"].rstrip("s"))
    prefix = f"traefik.http.middlewares.load-{name}.plugin.sablier"
    assert labels[f"{prefix}.group"] == name
    assert int(labels[f"{prefix}.blocking.timeout"].rstrip("m")) * 60 > start


def test_each_service_has_its_own_sablier_group() -> None:
    """One request must never wake both models on the single GPU."""
    groups = {_labels(name)["sablier.group"] for name in NAMES}
    assert len(groups) == len(NAMES)


@pytest.mark.parametrize(
    ("name", "volume"),
    [("llamacpp-qwen4", "llamacpp_qwen4_models"), ("llamacpp-qwen4-unsloth", "llamacpp_qwen4_unsloth_models")],
)
def test_weights_come_from_a_node_local_bind_not_a_windows_drive(name: str, volume: str) -> None:
    """The model volume is a host-directory bind whose default is a Linux path."""
    opts = _stack()["volumes"][volume]["driver_opts"]
    assert opts["o"] == "bind"
    assert opts["device"].split(":-", 1)[-1].startswith("/var/lib/")
    assert not re.search(r"[A-Za-z]:[\\/]|/mnt/[a-z]/", opts["device"])
    assert _service(name)["volumes"] == [f"{volume}:/models:ro"]
