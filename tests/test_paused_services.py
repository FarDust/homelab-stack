"""Services paused in the live Swarm must not come back with a stack deploy.

Decision record: docs/adr/paused_services_default_disabled_adr.md (a pause, not a retirement).
"""

import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).parents[1]
ADR = ROOT / "docs/adr/paused_services_default_disabled_adr.md"
POINTER = "paused_services_default_disabled_adr.md"
PAUSED = [
    ("stacks/apps/supabase.yml", "kong"),
    ("stacks/llms/agents.yml", "hermes"),
    ("stacks/llms/agents.yml", "honcho"),
    ("stacks/llms/agents.yml", "honcho-deriver"),
    ("stacks/main/maintenance.yml", "service-autoheal"),
    ("stacks/main/uptime.yml", "kuma"),
]
# Services of the same stacks that already declared zero before this change (retired or one-shot by their own records).
OTHER_ZERO = {("stacks/main/maintenance.yml", "authelia-db-backup")}


def _services(stack: str) -> dict:
    return yaml.safe_load((ROOT / stack).read_text())["services"]


@pytest.mark.parametrize(("stack", "name"), PAUSED)
def test_paused_service_deploys_at_zero_and_keeps_its_definition(stack: str, name: str) -> None:
    service = _services(stack)[name]
    deploy = service["deploy"]
    assert deploy.get("mode", "replicated") == "replicated"
    assert deploy["replicas"] == 0
    assert service["image"], "the definition stays in the source so a re-enable is one reviewed line"


@pytest.mark.parametrize(("stack", "name"), PAUSED)
def test_the_pointer_comment_sits_inside_the_deploy_block_of_the_service(stack: str, name: str) -> None:
    lines = (ROOT / stack).read_text().splitlines()
    start = lines.index(f"  {name}:")
    end = next((i for i in range(start + 1, len(lines)) if re.match(r"^  [A-Za-z0-9_-]+:\s*$", lines[i])), len(lines))
    block = lines[start:end]
    at = next(i for i, line in enumerate(block) if line.strip() == "replicas: 0")
    assert POINTER in block[at - 1] and block[at - 1].strip().startswith("#")
    assert any(line.strip() == "deploy:" for line in block[:at])


@pytest.mark.parametrize("stack", sorted({s for s, _ in PAUSED}))
def test_no_other_service_of_these_stacks_is_paused_by_accident(stack: str) -> None:
    paused = {name for s, name in [*PAUSED, *OTHER_ZERO] if s == stack}
    for name, service in _services(stack).items():
        deploy = service.get("deploy") or {}
        if name in paused:
            continue
        assert deploy.get("replicas", 1) != 0, f"{stack}:{name} declares zero replicas but is not in the paused set or the known list"


def test_the_record_names_each_service_in_backticks_and_lists_the_reenable_checks() -> None:
    text = ADR.read_text()
    for _, name in PAUSED:
        assert f"`{name}`" in text or any(f"`{prefix}_{name}`" in text for prefix in ("apps-supabase", "llms-agents", "main-maintenance", "main-uptime")), name
    assert "### Checks before a service is re-enabled" in text
    assert "Redis db 9" in text and "consumer" in text
    assert "not a retirement" in text or "not a decommissioning" in text
