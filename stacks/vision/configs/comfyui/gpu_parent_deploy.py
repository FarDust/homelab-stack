"""Validate and deploy the private GPU parent through the canonical stack command."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import typer
import yaml
from pydantic import BaseModel, Field, ValidationError, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from rich.console import Console


REGISTRY_IMAGE = (
    "us-central1-docker.pkg.dev/landing-fardust/public-docker/"
    "comfyui-cuda12.8-cudnn9-runtime@sha256:"
    "f125d597c7b21bdcc10180a141ded80b03b0d25f842b2255a2aa087f1cd794eb"
)
DEFAULT_PLACEMENT = "node.labels.gpu.class == high-end"
NODE_PREFIX = "node.id == "
QUALIFICATION_LABEL = "comfy.region.gpu.parent.config"
QUALIFICATION_PREFIX = f"node.labels.{QUALIFICATION_LABEL} == "
COMPOSE_FILE = Path("stacks/vision/generation.yml")
PARENT_MODULE = "stacks.vision.configs.comfyui.gpu_parent_deploy"
INTERNAL_WORKER_URL = "http://comfy-region-cpu:8188"


class ParentSelection(BaseSettings):
    """The three private settings are an atomic stock or qualified-local selection."""

    model_config = SettingsConfigDict(
        env_prefix="COMFY_REGION_GPU_PARENT_", env_ignore_empty=True
    )

    image: str = REGISTRY_IMAGE
    node_constraint: str = DEFAULT_PLACEMENT
    qualification_constraint: str = DEFAULT_PLACEMENT

    @model_validator(mode="after")
    def validate_selection(self) -> ParentSelection:
        if self.image == REGISTRY_IMAGE:
            if (
                self.node_constraint != DEFAULT_PLACEMENT
                or self.qualification_constraint != DEFAULT_PLACEMENT
            ):
                raise ValueError(
                    "registry rollback requires the default parent placement and qualification"
                )
            return self
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", self.image):
            raise ValueError(
                "local parent image must be an exact sha256 image config ID"
            )
        if not re.fullmatch(r"node\.id == [a-z0-9]{25}", self.node_constraint):
            raise ValueError(
                "local parent image requires one exact Swarm node ID constraint"
            )
        if self.qualification_constraint != QUALIFICATION_PREFIX + self.image:
            raise ValueError(
                "local parent image requires its exact owner qualification label constraint"
            )
        return self

    @property
    def node_id(self) -> str | None:
        return (
            None
            if self.image == REGISTRY_IMAGE
            else self.node_constraint.removeprefix(NODE_PREFIX)
        )


class NodeSpec(BaseModel):
    availability: str = Field(alias="Availability")
    labels: dict[str, str] = Field(alias="Labels")


class NodeStatus(BaseModel):
    state: str = Field(alias="State")


class SwarmNode(BaseModel):
    identity: str = Field(alias="ID")
    spec: NodeSpec = Field(alias="Spec")
    status: NodeStatus = Field(alias="Status")


class Placement(BaseModel):
    constraints: list[str]


class Deployment(BaseModel):
    placement: Placement


class ParentEnvironment(BaseModel):
    worker_url: str = Field(alias="COMFY_REGION_WORKER_URL")


class RenderedParent(BaseModel):
    image: str
    environment: ParentEnvironment
    deploy: Deployment


class ParentDeployError(RuntimeError):
    """A failed qualification or canonical deployment precondition."""


def verify_parent(
    selection: ParentSelection,
    parent: RenderedParent,
    inspect_node: Callable[[str], SwarmNode],
    *,
    require_dark: bool,
) -> None:
    """Verify the exact rendered image and placement before invoking deployment."""

    expected = [
        "node.labels.gpu == true",
        DEFAULT_PLACEMENT,
        selection.node_constraint,
        selection.qualification_constraint,
    ]
    if (
        parent.image != selection.image
        or parent.deploy.placement.constraints != expected
    ):
        raise ParentDeployError(
            "rendered GPU parent image or placement differs from the qualified selection"
        )
    worker_url = parent.environment.worker_url
    if require_dark and worker_url != "":
        raise ParentDeployError(
            "dark parent deployment requires the worker URL to be blank"
        )
    if worker_url and (worker_url != INTERNAL_WORKER_URL or selection.node_id is None):
        raise ParentDeployError(
            "worker dispatch requires the internal URL and a qualified local parent"
        )
    node_id = selection.node_id
    if node_id is None:
        return
    node = inspect_node(node_id)
    if (
        node.identity != node_id
        or node.spec.availability != "active"
        or node.status.state != "ready"
    ):
        raise ParentDeployError(
            "qualified GPU node is not the exact ready and active node"
        )
    labels = node.spec.labels
    if labels.get("gpu") != "true" or labels.get("gpu.class") != "high-end":
        raise ParentDeployError(
            "qualified node does not have the required GPU placement labels"
        )
    if labels.get(QUALIFICATION_LABEL) != selection.image:
        raise ParentDeployError(
            "GPU node qualification label does not bind the selected local image"
        )


def read_node(node_id: str) -> SwarmNode:
    completed = subprocess.run(
        ["docker", "node", "inspect", node_id],
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    )
    nodes = json.loads(completed.stdout)
    if not isinstance(nodes, list) or len(nodes) != 1:
        raise ParentDeployError("Swarm node inspection did not return one exact node")
    return SwarmNode.model_validate(nodes[0])


def read_rendered_parent(root: Path, compose_file: Path) -> RenderedParent | None:
    # The canonical deploy shell already evaluated .env. Render from that exact inherited environment.
    completed = subprocess.run(
        ["docker", "stack", "config", "-c", str(compose_file)],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    services = yaml.safe_load(completed.stdout)["services"]
    if "comfy-gpu" not in services:
        # A service-specific canonical deploy may target only the CPU worker.
        return None
    return RenderedParent.model_validate(services["comfy-gpu"])


def verify_effective(root: Path, compose_file: Path, *, require_dark: bool) -> bool:
    parent = read_rendered_parent(root, compose_file)
    if parent is None:
        if require_dark:
            raise ParentDeployError(
                "dark parent deployment requires the rendered GPU parent service"
            )
        return False
    verify_parent(ParentSelection(), parent, read_node, require_dark=require_dark)
    return True


def qualify(root: Path) -> None:
    try:
        from cluster_utils.deployment.command import workspace_shell_command
    except ImportError as error:
        raise ParentDeployError(
            "canonical GPU parent preflight support must be installed"
        ) from error

    command = workspace_shell_command(
        root,
        sys.executable,
        "-m",
        PARENT_MODULE,
        "verify-effective",
        "--compose-file",
        str(COMPOSE_FILE),
        "--dark",
    )
    subprocess.run(["bash", "-c", command], cwd=root, check=True)


def canonical_guard_version() -> int:
    try:
        from cluster_utils.deployment.command import COMFY_PARENT_PREFLIGHT_VERSION
    except ImportError as error:
        raise ParentDeployError(
            "canonical GPU parent preflight support must be installed"
        ) from error

    return COMFY_PARENT_PREFLIGHT_VERSION


def deploy_dark(root: Path) -> None:
    if canonical_guard_version() != 1:
        raise ParentDeployError(
            "canonical GPU parent preflight support must be installed"
        )
    subprocess.run(
        [
            "uv",
            "run",
            "--locked",
            "cluster-utils",
            "deploy",
            "service",
            "comfy-gpu",
            "--compose-file",
            str(COMPOSE_FILE),
            "--stack-name",
            "vision-generation",
            "--require-dark-comfy-parent",
        ],
        cwd=root,
        check=True,
        env={**os.environ, "CLUSTER_UTILS_WORKDIR": str(root)},
    )


app = typer.Typer(add_completion=False, no_args_is_help=True)
console = Console(stderr=True)


def guarded(action: Callable[[Path], object]) -> None:
    try:
        action(Path.cwd().resolve())
    except ValidationError as error:
        # A validation error contains raw environment/node values by default; report only safe messages.
        console.print(
            "GPU parent validation failed: "
            + "; ".join(item["msg"] for item in error.errors()),
            markup=False,
        )
        raise typer.Exit(1) from None
    except ParentDeployError as error:
        console.print(str(error), markup=False)
        raise typer.Exit(1) from None
    except (
        OSError,
        ImportError,
        subprocess.SubprocessError,
        KeyError,
        TypeError,
        yaml.YAMLError,
        json.JSONDecodeError,
    ):
        console.print(
            "GPU parent qualification or canonical deployment operation failed",
            markup=False,
        )
        raise typer.Exit(1) from None


@app.command()
def check() -> None:
    """Read and verify the private dark selection and actual Swarm node without changing it."""
    guarded(qualify)
    console.print("GPU parent dark selection verified", markup=False)


@app.command("deploy-dark")
def deploy() -> None:
    """Verify the private dark selection, then invoke the canonical service deployment."""
    guarded(deploy_dark)


@app.command("verify-effective")
def effective(
    compose_file: Path = typer.Option(..., "--compose-file"),
    dark: bool = typer.Option(False, "--dark"),
) -> None:
    """Canonical preflight after sourcing .env, before deploying the same Compose file."""
    guarded(lambda root: verify_effective(root, compose_file, require_dark=dark))


if __name__ == "__main__":
    app()
