"""Dark GPU parent selection and the existing canonical deployment boundary."""

from pathlib import Path
from unittest.mock import Mock

import pytest
import yaml
from pydantic import ValidationError

from stacks.vision.configs.comfyui import gpu_parent_deploy as parent


ROOT = Path(__file__).resolve().parents[1]
IMAGE = "sha256:" + "a" * 64
NODE = "b" * 25
NODE_CONSTRAINT = parent.NODE_PREFIX + NODE
QUALIFICATION = parent.QUALIFICATION_PREFIX + IMAGE


def local_selection(**overrides: str) -> parent.ParentSelection:
    fields = {
        "image": IMAGE,
        "node_constraint": NODE_CONSTRAINT,
        "qualification_constraint": QUALIFICATION,
    }
    fields.update(overrides)
    return parent.ParentSelection(**fields)


def rendered(
    selection: parent.ParentSelection, worker_url: str = ""
) -> parent.RenderedParent:
    return parent.RenderedParent.model_validate(
        {
            "image": selection.image,
            "environment": {"COMFY_REGION_WORKER_URL": worker_url},
            "deploy": {
                "placement": {
                    "constraints": [
                        "node.labels.gpu == true",
                        parent.DEFAULT_PLACEMENT,
                        selection.node_constraint,
                        selection.qualification_constraint,
                    ]
                }
            },
        }
    )


def qualified_node(**overrides: object) -> parent.SwarmNode:
    data = {
        "ID": NODE,
        "Status": {"State": "ready"},
        "Spec": {
            "Availability": "active",
            "Labels": {
                "gpu": "true",
                "gpu.class": "high-end",
                parent.QUALIFICATION_LABEL: IMAGE,
            },
        },
    }
    data.update(overrides)
    return parent.SwarmNode.model_validate(data)


def test_source_default_retains_registry_and_existing_placement() -> None:
    stack = yaml.safe_load((ROOT / parent.COMPOSE_FILE).read_text(encoding="utf-8"))
    gpu = stack["services"]["comfy-gpu"]
    native = stack["x-comfy-native-image"]
    assert native["registry"] == parent.REGISTRY_IMAGE
    assert (
        gpu["image"] == "${COMFY_REGION_GPU_PARENT_IMAGE:-" + native["registry"] + "}"
    )
    assert gpu["deploy"]["placement"]["constraints"] == [
        "node.labels.gpu == true",
        parent.DEFAULT_PLACEMENT,
        "${COMFY_REGION_GPU_PARENT_NODE_CONSTRAINT:-" + parent.DEFAULT_PLACEMENT + "}",
        "${COMFY_REGION_GPU_PARENT_QUALIFICATION_CONSTRAINT:-"
        + parent.DEFAULT_PLACEMENT
        + "}",
    ]
    assert stack["services"]["comfy-region-cpu"]["image"] == native["local-config"]
    assert "COMFY_REGION_WORKER_URL=${COMFY_REGION_WORKER_URL:-}" in gpu["environment"]


def test_registry_default_and_rollback_skip_node_qualification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for variable in ("IMAGE", "NODE_CONSTRAINT", "QUALIFICATION_CONSTRAINT"):
        monkeypatch.delenv("COMFY_REGION_GPU_PARENT_" + variable, raising=False)
    selection = parent.ParentSelection()
    assert selection.image == parent.REGISTRY_IMAGE
    assert selection.node_id is None
    inspect = Mock()
    parent.verify_parent(selection, rendered(selection), inspect, require_dark=True)
    inspect.assert_not_called()


def test_exact_local_selection_uses_private_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("COMFY_REGION_GPU_PARENT_IMAGE", IMAGE)
    monkeypatch.setenv("COMFY_REGION_GPU_PARENT_NODE_CONSTRAINT", NODE_CONSTRAINT)
    monkeypatch.setenv(
        "COMFY_REGION_GPU_PARENT_QUALIFICATION_CONSTRAINT", QUALIFICATION
    )
    selection = parent.ParentSelection()
    assert selection.node_id == NODE
    inspect = Mock(return_value=qualified_node())
    parent.verify_parent(selection, rendered(selection), inspect, require_dark=True)
    inspect.assert_called_once_with(NODE)


@pytest.mark.parametrize(
    "overrides",
    [
        {"image": "example/image:latest"},
        {"image": "sha256:1234"},
        {"node_constraint": parent.DEFAULT_PLACEMENT},
        {"node_constraint": "node.id == invalid"},
        {"qualification_constraint": parent.DEFAULT_PLACEMENT},
        {
            "qualification_constraint": parent.QUALIFICATION_PREFIX
            + "sha256:"
            + "c" * 64
        },
        {"image": parent.REGISTRY_IMAGE},
    ],
)
def test_rejects_partial_or_mutable_selection(overrides: dict[str, str]) -> None:
    with pytest.raises(ValidationError):
        local_selection(**overrides)


@pytest.mark.parametrize(
    "overrides",
    [
        {"ID": "c" * 25},
        {"Status": {"State": "down"}},
        {"Spec": {"Availability": "drain", "Labels": {}}},
        {
            "Spec": {
                "Availability": "active",
                "Labels": {"gpu": "true", "gpu.class": "low-end"},
            }
        },
        {
            "Spec": {
                "Availability": "active",
                "Labels": {"gpu": "true", "gpu.class": "high-end"},
            }
        },
        {
            "Spec": {
                "Availability": "active",
                "Labels": {
                    "gpu": "true",
                    "gpu.class": "high-end",
                    parent.QUALIFICATION_LABEL: "incorrect",
                },
            }
        },
    ],
)
def test_rejects_unqualified_actual_node(overrides: dict[str, object]) -> None:
    selection = local_selection()
    with pytest.raises(parent.ParentDeployError):
        parent.verify_parent(
            selection,
            rendered(selection),
            Mock(return_value=qualified_node(**overrides)),
            require_dark=True,
        )


def test_dark_deployment_rejects_active_worker_route_and_render_drift() -> None:
    selection = local_selection()
    inspect = Mock(return_value=qualified_node())
    with pytest.raises(parent.ParentDeployError, match="worker URL"):
        parent.verify_parent(
            selection,
            rendered(selection, "http://comfy-region-cpu:8188"),
            inspect,
            require_dark=True,
        )
    with pytest.raises(parent.ParentDeployError, match="image or placement"):
        parent.verify_parent(
            selection,
            rendered(parent.ParentSelection(image=parent.REGISTRY_IMAGE)),
            inspect,
            require_dark=True,
        )
    inspect.assert_not_called()


def test_generic_deploy_allows_only_the_qualified_active_worker_route() -> None:
    selection = local_selection()
    inspect = Mock(return_value=qualified_node())
    parent.verify_parent(
        selection,
        rendered(selection, parent.INTERNAL_WORKER_URL),
        inspect,
        require_dark=False,
    )
    with pytest.raises(parent.ParentDeployError, match="internal URL"):
        parent.verify_parent(
            selection,
            rendered(selection, "https://example.test"),
            inspect,
            require_dark=False,
        )
    stock = parent.ParentSelection(
        image=parent.REGISTRY_IMAGE,
        node_constraint=parent.DEFAULT_PLACEMENT,
        qualification_constraint=parent.DEFAULT_PLACEMENT,
    )
    with pytest.raises(parent.ParentDeployError, match="qualified local parent"):
        parent.verify_parent(
            stock,
            rendered(stock, parent.INTERNAL_WORKER_URL),
            inspect,
            require_dark=False,
        )


def test_effective_preflight_checks_current_values_and_skips_a_cpu_only_deploy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    selection = local_selection()
    monkeypatch.setenv("COMFY_REGION_GPU_PARENT_IMAGE", IMAGE)
    monkeypatch.setenv("COMFY_REGION_GPU_PARENT_NODE_CONSTRAINT", NODE_CONSTRAINT)
    monkeypatch.setenv(
        "COMFY_REGION_GPU_PARENT_QUALIFICATION_CONSTRAINT", QUALIFICATION
    )
    renderer = Mock(return_value=rendered(selection))
    inspect = Mock(return_value=qualified_node())
    monkeypatch.setattr(parent, "read_rendered_parent", renderer)
    monkeypatch.setattr(parent, "read_node", inspect)
    assert (
        parent.verify_effective(tmp_path, parent.COMPOSE_FILE, require_dark=False)
        is True
    )
    renderer.assert_called_once_with(tmp_path, parent.COMPOSE_FILE)
    inspect.assert_called_once_with(NODE)
    # The exact effective settings are revalidated at submission, including any changed value.
    monkeypatch.setenv(
        "COMFY_REGION_GPU_PARENT_NODE_CONSTRAINT", parent.DEFAULT_PLACEMENT
    )
    with pytest.raises(ValidationError):
        parent.verify_effective(tmp_path, parent.COMPOSE_FILE, require_dark=False)
    renderer.return_value = None
    inspect.reset_mock()
    assert (
        parent.verify_effective(tmp_path, parent.COMPOSE_FILE, require_dark=False)
        is False
    )
    inspect.assert_not_called()
    with pytest.raises(parent.ParentDeployError, match="rendered GPU parent"):
        parent.verify_effective(tmp_path, parent.COMPOSE_FILE, require_dark=True)


def test_effective_renderer_invokes_docker_directly_without_resourcing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    selection = local_selection()
    document = {
        "services": {"comfy-gpu": rendered(selection).model_dump(by_alias=True)}
    }
    command = Mock(return_value=Mock(stdout=yaml.safe_dump(document)))
    monkeypatch.setattr(parent.subprocess, "run", command)
    compose = Path("stacks/vision/service temporary.yml")
    observed = parent.read_rendered_parent(tmp_path, compose)
    assert observed == rendered(selection)
    assert command.call_args.args[0] == [
        "docker",
        "stack",
        "config",
        "-c",
        str(compose),
    ]
    assert command.call_args.kwargs["cwd"] == tmp_path
    assert command.call_args.kwargs["check"] is True


def test_deploy_uses_the_canonical_service_command_with_mandatory_preflight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    capability = Mock(return_value=1)
    submit = Mock()
    monkeypatch.setattr(parent, "canonical_guard_version", capability)
    monkeypatch.setattr(parent.subprocess, "run", submit)
    parent.deploy_dark(tmp_path)
    capability.assert_called_once_with()
    assert submit.call_args.args[0] == [
        "uv",
        "run",
        "--locked",
        "cluster-utils",
        "deploy",
        "service",
        "comfy-gpu",
        "--compose-file",
        str(parent.COMPOSE_FILE),
        "--stack-name",
        "vision-generation",
        "--require-dark-comfy-parent",
    ]
    assert submit.call_args.kwargs["check"] is True
    assert submit.call_args.kwargs["cwd"] == tmp_path
    assert submit.call_args.kwargs["env"]["CLUSTER_UTILS_WORKDIR"] == str(tmp_path)
    capability.return_value = 0
    submit.reset_mock()
    with pytest.raises(parent.ParentDeployError, match="must be installed"):
        parent.deploy_dark(tmp_path)
    submit.assert_not_called()
