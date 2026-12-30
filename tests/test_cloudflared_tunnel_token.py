"""Tunnel tokens reach cloudflared as a file; as decided in docs/adr/cloudflared_tunnel_token_secret_adr.md."""

from pathlib import Path

import pytest
import yaml

STACKS = Path(__file__).resolve().parents[1] / "stacks"
DOCUMENTS = [(path, yaml.safe_load(path.read_text(encoding="utf-8"))) for path in sorted(STACKS.rglob("*.yml"))]
SERVICES = [
    pytest.param(service, id=f"{path.stem}:{name}")
    for path, document in DOCUMENTS
    if isinstance(document, dict) and isinstance(document.get("services"), dict)
    for name, service in document["services"].items()
    if "cloudflare/cloudflared" in str(service.get("image"))
]


def test_a_connector_is_found():
    assert SERVICES


@pytest.mark.parametrize("service", SERVICES)
def test_the_connector_stays_on_the_stable_nodes(service):
    constraints = service["deploy"]["placement"]["constraints"]
    assert set(constraints) == {"node.labels.storage.manager == true", "node.labels.node.ephemeral != true"}


@pytest.mark.parametrize("service", SERVICES)
def test_the_token_is_a_mounted_secret(service):
    command = service["command"] if isinstance(service["command"], list) else service["command"].split()
    assert "--token" not in command and not any(part.startswith("--token=") for part in command)
    assert "TUNNEL_TOKEN" not in str(service.get("environment"))
    path = command[command.index("--token-file") + 1]
    assert path in {f"/run/secrets/{secret['target']}" for secret in service["secrets"]}
