"""Contract tests for services that must stay off a person's roaming node.

Decision record: docs/adr/roaming_node_placement_adr.md.
"""

from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).parents[1]
NOT_ROAMING = "node.labels.site.name != roaming"


def _deploy(stack: str, name: str) -> dict:
    return yaml.safe_load((ROOT / stack).read_text(encoding="utf-8"))["services"][name]["deploy"]


@pytest.mark.parametrize(
    ("stack", "name"),
    [
        ("stacks/main/maintenance.yml", "disk-cleanup"),
        ("stacks/main/monitoring.yml", "cadvisor"),
        ("stacks/main/security.yml", "crowdsec"),
        ("stacks/main/traefik.yml", "authelia-users"),
        ("stacks/llms/mcp.yml", "mcp-playwright"),
    ],
)
def test_service_stays_off_roaming_nodes(stack: str, name: str) -> None:
    assert NOT_ROAMING in _deploy(stack, name)["placement"]["constraints"]


@pytest.mark.parametrize("name", ["node-exporter", "docker-health-telegraf"])
def test_node_metrics_still_cover_roaming_nodes(name: str) -> None:
    assert NOT_ROAMING not in _deploy("stacks/main/monitoring.yml", name)["placement"]["constraints"]


def test_factorio_world_stays_on_a_durable_worker() -> None:
    deploy = _deploy("stacks/hobby/gaming.yml", "factorio")
    assert deploy.get("mode", "replicated") == "replicated"
    assert deploy["replicas"] == 1
    assert "node.role != manager" in deploy["placement"]["constraints"]
    assert "node.labels.node.ephemeral != true" in deploy["placement"]["constraints"]
    assert "traefik.swarm.network=traefik-public" in deploy["labels"]
