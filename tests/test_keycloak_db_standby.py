"""The Keycloak database has a streaming standby; see docs/adr/keycloak_db_standby_adr.md."""

from __future__ import annotations

from pathlib import Path

import yaml

MAIN = Path(__file__).resolve().parents[1] / "stacks" / "main"
REPLICA = yaml.safe_load((MAIN / "identity-replica.yml").read_text(encoding="utf-8"))
IDENTITY = yaml.safe_load((MAIN / "identity.yml").read_text(encoding="utf-8"))
STANDBY = REPLICA["services"]["keycloak-db-standby"]


def _env(service: dict) -> dict[str, str]:
    return dict(item.split("=", 1) for item in service["environment"])


def test_standby_never_shares_a_node_with_the_primary() -> None:
    primary = IDENTITY["services"]["keycloak-db"]["deploy"]["placement"]["constraints"]
    standby = STANDBY["deploy"]["placement"]["constraints"]
    assert "node.labels.load.tier == heavy" in primary
    assert "node.labels.load.tier == light" in standby
    assert "node.labels.node.ephemeral != true" in standby


def test_standby_runs_the_same_image_as_the_primary() -> None:
    assert STANDBY["image"] == IDENTITY["services"]["keycloak-db"]["image"]


def test_keycloak_follows_the_writable_server_and_prefers_a_promoted_standby() -> None:
    url = _env(IDENTITY["services"]["keycloak"])["KC_DB_URL"]
    assert url.startswith("jdbc:postgresql://keycloak-db-standby:5432,keycloak-db:5432/keycloak?")
    options = url.split("?", 1)[1].split("&")
    # Without these a Keycloak could write to a read-only server, or hang on a server that went silent.
    assert "targetServerType=primary" in options
    assert "connectTimeout=3" in options
    assert any(option.startswith("socketTimeout=") for option in options)


def test_a_dead_standby_cannot_fill_the_disk_of_the_primary() -> None:
    assert _env(STANDBY)["MAX_SLOT_WAL_KEEP_SIZE"] == "1GB"


def test_nothing_is_published_and_no_password_is_in_the_environment() -> None:
    for service in REPLICA["services"].values():
        assert "ports" not in service
        for name, value in _env(service).items():
            assert "PASS" not in name or (name.endswith("_FILE") and value.startswith("/run/secrets/")), name


def test_alerts_watch_the_slot_the_standby_uses() -> None:
    slot = _env(STANDBY)["REPLICATION_SLOT"]
    groups = yaml.safe_load((MAIN / "configs/prometheus/alert.rules").read_text(encoding="utf-8"))["groups"]
    rules = next(group["rules"] for group in groups if group["name"] == "keycloak-db-standby")
    assert len(rules) == 3
    assert all(f'slot_name="{slot}"' in rule["expr"] for rule in rules)
