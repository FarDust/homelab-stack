"""Every Gatus check must be able to fail.

Decision record: docs/adr/gatus_checks_must_fail_adr.md. For a TCP endpoint `[STATUS] == 0` is also
what a failed connect returns, so a check built on it always passes.
"""

import re
from pathlib import Path

import pytest
import yaml

CONFIG = Path(__file__).parents[1] / "stacks/main/configs/gatus/config.yml"
ENDPOINTS = yaml.safe_load(CONFIG.read_text(encoding="utf-8"))["endpoints"]
IDS = [e["name"] for e in ENDPOINTS]


def test_config_declares_endpoints() -> None:
    assert ENDPOINTS


@pytest.mark.parametrize("endpoint", ENDPOINTS, ids=IDS)
def test_endpoint_requires_a_successful_connection(endpoint: dict) -> None:
    assert "[CONNECTED] == true" in endpoint["conditions"]


@pytest.mark.parametrize("endpoint", ENDPOINTS, ids=IDS)
def test_endpoint_bounds_response_time(endpoint: dict) -> None:
    assert any(c.startswith("[RESPONSE_TIME] <") for c in endpoint["conditions"])


@pytest.mark.parametrize("endpoint", ENDPOINTS, ids=IDS)
def test_endpoint_does_not_accept_status_zero(endpoint: dict) -> None:
    assert not any(c.replace(" ", "") == "[STATUS]==0" for c in endpoint["conditions"])


@pytest.mark.parametrize("endpoint", ENDPOINTS, ids=IDS)
def test_endpoint_timeout_is_shorter_than_the_default(endpoint: dict) -> None:
    match = re.fullmatch(r"(\d+)(ms|s)", endpoint["client"]["timeout"])
    assert match, "timeout must be an integer in ms or s"
    seconds = int(match[1]) / (1000 if match[2] == "ms" else 1)
    assert seconds < 10


@pytest.mark.parametrize("endpoint", [e for e in ENDPOINTS if e["url"].startswith("tcp://")], ids=lambda e: e["name"])
def test_tcp_endpoint_does_not_target_an_sni_routed_ingress_name(endpoint: dict) -> None:
    # A plain connect to the Traefik SNI route never completes; use the Swarm service on the shared network.
    assert "LOCAL_DOMAIN" not in endpoint["url"]
