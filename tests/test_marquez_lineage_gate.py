"""The authenticated Marquez write route; as decided in docs/adr/lineage_write_gate_adr.md."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
STACK = yaml.safe_load((ROOT / "stacks/devtools/lineage.yml").read_text(encoding="utf-8"))
GATE_CONFIG = tomllib.loads((ROOT / "stacks/devtools/configs/lineage/lineage-gate.cfg").read_text(encoding="utf-8"))


def _labels(service: str) -> dict[str, str]:
    return dict(label.split("=", 1) for label in STACK["services"][service]["deploy"]["labels"])


def test_write_route_accepts_only_the_lineage_endpoint_and_uses_the_gate() -> None:
    labels = _labels("marquez")
    router = "traefik.http.routers.lineage-marquez-write"
    assert "Method(`POST`)" in labels[f"{router}.rule"]
    assert "Path(`/api/v1/lineage`)" in labels[f"{router}.rule"]
    assert labels[f"{router}.middlewares"] == "lineage-gate@swarm"


def test_middleware_is_declared_on_a_service_that_has_a_port() -> None:
    middleware = "traefik.http.middlewares.lineage-gate.forwardauth.address"
    owners = [name for name in STACK["services"] if middleware in _labels(name)]
    assert owners == ["marquez"]
    labels = _labels("marquez")
    assert labels["traefik.enable"] == "true"
    assert any(name.endswith(".loadbalancer.server.port") for name in labels)
    assert labels[middleware] == "http://devtools-lineage_lineage-gate:4180/oauth2/auth"


def test_gate_is_internal_pinned_and_monitored() -> None:
    gate = STACK["services"]["lineage-gate"]
    assert _labels("lineage-gate")["traefik.enable"] == "false"
    assert re.search(r"@sha256:[0-9a-f]{64}$", gate["image"])
    assert gate["healthcheck"]["test"][-1].endswith("/ping")
    assert gate["deploy"]["rollback_config"]


def test_gate_accepts_bearer_tokens_for_its_own_audience_only() -> None:
    environment = dict(entry.split("=", 1) for entry in STACK["services"]["lineage-gate"]["environment"])
    assert environment["OAUTH2_PROXY_CLIENT_ID"] == "marquez-lineage-gate"
    assert environment["OAUTH2_PROXY_OIDC_ISSUER_URL"].endswith("/realms/cluster-services")
    assert GATE_CONFIG["skip_jwt_bearer_tokens"] is True
    settings = {name.lower() for name in environment} | {name.lower() for name in GATE_CONFIG}
    assert not [name for name in settings if "audience" in name or "skip_auth" in name or "extra_jwt" in name]
