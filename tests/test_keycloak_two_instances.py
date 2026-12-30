"""Login must survive the loss of one instance; see docs/adr/keycloak_two_instances_adr.md."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
MAIN = ROOT / "stacks" / "main"
STABLE = {"node.labels.storage.manager == true", "node.labels.node.ephemeral != true"}


def _service(stack: str, name: str) -> dict:
    return yaml.safe_load((MAIN / f"{stack}.yml").read_text(encoding="utf-8"))["services"][name]


@pytest.mark.parametrize(("stack", "name"), [("identity", "keycloak"), ("identity-gateway", "oauth2-proxy")])
def test_two_copies_on_two_stable_nodes(stack: str, name: str) -> None:
    deploy = _service(stack, name)["deploy"]
    assert deploy["replicas"] == 2
    assert deploy["placement"]["max_replicas_per_node"] == 1
    assert set(deploy["placement"]["constraints"]) == STABLE
    # start-first cannot place a third task on two nodes and would hang the update.
    assert deploy["update_config"]["order"] == "stop-first"
    assert deploy["update_config"].get("parallelism", 1) == 1


@pytest.mark.parametrize(
    ("stack", "name"), [("identity", "keycloak"), ("identity", "keycloak-db"), ("identity-gateway", "oauth2-proxy")]
)
def test_login_services_restart_after_any_exit(stack: str, name: str) -> None:
    policy = _service(stack, name)["deploy"]["restart_policy"]
    assert policy["condition"] == "any"
    assert "max_attempts" not in policy


def test_the_shared_login_middleware_lives_with_the_login_service() -> None:
    """Traefik forgets the labels of a stopped service, and every router that names the middleware then stops too."""
    prefix = "traefik.http.middlewares.oauth2-proxy-forward-auth."
    owners = {
        (path.name, name)
        for path in (ROOT / "stacks").glob("*/*.yml")
        for name, service in ((yaml.safe_load(path.read_text(encoding="utf-8")) or {}).get("services") or {}).items()
        if prefix in str((service.get("deploy") or {}).get("labels"))
    }
    assert owners == {("identity-gateway.yml", "oauth2-proxy")}


def test_docker_health_check_tolerates_a_saturated_node() -> None:
    check = _service("identity", "keycloak")["healthcheck"]
    assert "/health/live" in check["test"][-1]
    assert check["start_period"] == "300s"
    assert check["retries"] >= 10


def test_traefik_routes_only_to_ready_instances_and_keeps_the_browser_on_one() -> None:
    labels = dict(label.split("=", 1) for label in _service("identity", "keycloak")["deploy"]["labels"])
    balancer = "traefik.http.services.keycloak.loadbalancer."
    assert labels[balancer + "healthcheck.path"] == "/health/ready"
    assert labels[balancer + "healthcheck.port"] == "9000"
    assert labels[balancer + "sticky.cookie.secure"] == "true"
    # A slow shared database must not drop both instances at once.
    assert int(labels[balancer + "healthcheck.timeout"].removesuffix("s")) >= 15
    assert labels[balancer + "sticky.cookie.samesite"] == "none"
    assert labels["traefik.http.routers.keycloak.middlewares"] == "keycloak-retry"
    # The management port must never have a router of its own.
    assert labels[balancer + "server.port"] == "8080"


def test_cluster_traffic_is_bound_to_the_internal_network() -> None:
    service = _service("identity", "keycloak")
    (bind,) = [arg for arg in service["command"] if arg.startswith("--cache-embedded-network-bind-address=")]
    assert bind.split("=", 1)[1] == r"match-address:10\.0\.12\..*,SITE_LOCAL"
    assert "keycloak-internal" in service["networks"]
    assert "ports" not in service


def test_oauth2_proxy_receives_requests_only_when_it_listens() -> None:
    service = _service("identity-gateway", "oauth2-proxy")
    # The default image has no shell or wget, so the check would always fail there.
    assert "-alpine@sha256:" in service["image"]
    assert service["healthcheck"]["test"][-1].endswith(":4180/ping")
    assert service["user"] == "65532:65532"
