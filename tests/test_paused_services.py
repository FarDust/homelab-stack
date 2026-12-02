"""Services paused in the live Swarm must not come back with a stack deploy.

Decision record: docs/adr/paused_services_default_disabled_adr.md (a pause, not a retirement).
"""

from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).parents[1]
ADR = ROOT / "docs/adr/paused_services_default_disabled_adr.md"
PAUSED = [
    ("stacks/apps/supabase.yml", "kong"),
    ("stacks/llms/agents.yml", "hermes"),
    ("stacks/llms/agents.yml", "honcho"),
    ("stacks/llms/agents.yml", "honcho-deriver"),
    ("stacks/main/maintenance.yml", "service-autoheal"),
    ("stacks/main/uptime.yml", "kuma"),
]


@pytest.mark.parametrize(("stack", "name"), PAUSED)
def test_paused_service_deploys_at_zero_and_keeps_its_definition(stack: str, name: str) -> None:
    service = yaml.safe_load((ROOT / stack).read_text())["services"][name]
    deploy = service["deploy"]
    assert deploy.get("mode", "replicated") == "replicated"
    assert deploy["replicas"] == 0
    assert service["image"], "the definition stays in the source so a re-enable is one reviewed line"


def test_each_paused_service_is_named_in_the_record_with_the_reenable_checks() -> None:
    text = ADR.read_text()
    for _, name in PAUSED:
        assert f"`{name}`" in text or f"`apps-supabase_{name}`" in text or f"`llms-agents_{name}`" in text or name in text
    assert "### Checks before a service is re-enabled" in text
    assert "Redis db 9" in text and "consumer" in text
    assert "not a decommissioning" in text


def test_the_comment_points_at_the_record_in_every_stack() -> None:
    for stack in {s for s, _ in PAUSED}:
        assert "paused_services_default_disabled_adr.md" in (ROOT / stack).read_text()
