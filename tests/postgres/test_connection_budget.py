"""Idle pools and alerts of the shared PostgreSQL; as decided in docs/adr/postgres_connection_budget_adr.md."""

from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
RULES = ROOT / "stacks/main/configs/grafana/provisioning/alerting/behavioral_rules.yml"


def _load(path: str) -> dict:
    return yaml.safe_load((ROOT / path).read_text(encoding="utf-8"))


def _rule(uid: str) -> dict:
    groups = yaml.safe_load(RULES.read_text(encoding="utf-8"))["groups"]
    (rule,) = [rule for group in groups for rule in group["rules"] if rule["uid"] == uid]
    return rule


def _query(rule: dict) -> str:
    (expression,) = [item["model"]["expr"] for item in rule["data"] if item["refId"] == "A"]
    return expression


def _threshold(rule: dict) -> dict:
    (model,) = [item["model"] for item in rule["data"] if item["refId"] == "C"]
    (condition,) = model["conditions"]
    return condition["evaluator"]


def test_apps_pooler_keeps_a_small_metadata_pool() -> None:
    environment = _load("stacks/main/storage.yml")["services"]["supavisor-apps"]["environment"]
    values = dict(entry.split("=", 1) for entry in environment)
    assert int(values["DB_POOL_SIZE"]) == 3


def test_marquez_bounds_its_pool() -> None:
    database = _load("stacks/devtools/configs/lineage/marquez-config.yml")["db"]
    assert (database["initialSize"], database["minSize"], database["maxSize"]) == (1, 2, 10)


def test_marquez_config_can_change_in_place() -> None:
    """Swarm refuses new content under an existing config name."""
    config = _load("stacks/devtools/lineage.yml")["configs"]["lineage_marquez_config_yml"]
    assert config["name"].endswith("-${CONFIG_VERSION:-0}")


def test_near_limit_alert_compares_each_server_with_its_usable_slots() -> None:
    rule = _rule("pg_server_connections_near_limit")
    query = _query(rule)
    assert "sum by (job, instance)" in query
    assert "/ on (job, instance)" in query
    assert 'backend_type="client backend"' in query
    assert "pg_settings_superuser_reserved_connections" in query
    assert _threshold(rule) == {"params": [0.85], "type": "gt"}
    assert rule["for"] == "10m"


def test_near_limit_alert_survives_a_refused_exporter() -> None:
    """The query always returns a ratio, so a gap keeps the state and a normal value still resolves it."""
    rule = _rule("pg_server_connections_near_limit")
    assert ">" not in _query(rule)
    assert rule["noDataState"] == "KeepLast"
    assert "avg_over_time(" in _query(rule)


def test_messages_show_one_number() -> None:
    """In a Grafana-managed rule $value is a text with every query, not a number."""
    for uid in ("pg_server_connections_near_limit", "pg_connections_refused"):
        text = " ".join(_rule(uid)["annotations"].values())
        assert "$value " not in text
        assert "$values." in text


def test_a_single_refusal_fires() -> None:
    rule = _rule("pg_connections_refused")
    assert "remaining connection slots" in _query(rule)
    assert "main-storage_postgres" in _query(rule)
    assert _threshold(rule) == {"params": [0], "type": "gt"}
    assert rule["noDataState"] == "OK"
    assert rule["for"] == "0s"
    assert rule["labels"]["severity"] == "critical"
