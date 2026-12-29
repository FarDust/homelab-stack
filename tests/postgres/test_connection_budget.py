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
    assert "sum by (job)" in query
    assert "/ on (job)" in query.replace("\n", " ").replace("  ", " ")
    assert "instance" not in query
    assert 'backend_type="client backend"' in query
    flat = " ".join(query.split())
    assert (
        "(max by (job) (pg_settings_max_connections) - max by (job) (pg_settings_superuser_reserved_connections)"
        " - max by (job) (pg_settings_reserved_connections))"
    ) in flat
    assert rule["condition"] == "C"
    assert "$values.A.Value" in rule["annotations"]["description"]
    assert _threshold(rule) == {"params": [0.85], "type": "gt"}
    assert rule["for"] == "10m"


def test_near_limit_alert_survives_a_refused_exporter() -> None:
    """One missing server is a missing series, not NoData, so the query itself holds the last ratio."""
    rule = _rule("pg_server_connections_near_limit")
    assert ">" not in _query(rule)
    assert (rule["noDataState"], rule["execErrState"]) == ("KeepLast", "KeepLast")
    assert _query(rule).startswith("last_over_time((")
    assert _query(rule).rstrip().endswith(")[30m:1m])")


def test_near_limit_alert_averages_before_it_holds() -> None:
    """The raw count crosses the threshold so often that the 10-minute wait keeps restarting."""
    query = " ".join(_query(_rule("pg_server_connections_near_limit")).split())
    assert query.startswith("last_over_time(( avg_over_time(( sum by (job)")
    assert query.endswith(")[5m:30s]) )[30m:1m])")


def test_a_server_without_metrics_is_reported() -> None:
    rule = _rule("pg_exporter_missing")
    assert " ".join(_query(rule).split()) == (
        'absent(pg_settings_max_connections{job="postgres-exporter"})'
        ' or absent(pg_settings_max_connections{job="keycloak-db-exporter"})'
    )
    data = {item["refId"]: item for item in rule["data"]}
    assert data["A"]["datasourceUid"] == "PBFA97CFB590B2093"
    assert data["A"]["model"]["instant"] is True
    assert data["C"]["model"]["expression"] == "A"
    assert rule["condition"] == "C"
    assert _threshold(rule) == {"params": [0], "type": "gt"}
    assert (rule["noDataState"], rule["execErrState"], rule["for"]) == ("OK", "Error", "10m")


def test_rules_are_wired_to_their_data() -> None:
    near = {item["refId"]: item for item in _rule("pg_server_connections_near_limit")["data"]}
    assert near["A"]["datasourceUid"] == "PBFA97CFB590B2093"
    assert near["C"]["model"]["expression"] == "A"
    refused = {item["refId"]: item for item in _rule("pg_connections_refused")["data"]}
    assert refused["A"]["datasourceUid"] == "P8E80F9AEF21F6940"
    assert refused["A"]["model"]["queryType"] == "instant"
    assert (refused["B"]["model"]["expression"], refused["B"]["model"]["reducer"]) == ("A", "last")
    assert refused["C"]["model"]["expression"] == "B"


def test_messages_show_one_number() -> None:
    """In a Grafana-managed rule $value is a text with every query, not a number."""
    for uid in ("pg_server_connections_near_limit", "pg_connections_refused", "pg_role_connections_near_limit"):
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


def test_role_alert_matches_roles_within_one_server() -> None:
    """Two servers have the same built-in roles, so a match on rolname alone fails on every evaluation."""
    query = " ".join(_query(_rule("pg_role_connections_near_limit")).split())
    assert "sum by (job, rolname) (pg_role_activity_connections) / on (job, rolname)" in query
    assert "max by (job, rolname) (pg_roles_connection_limit) > 0" in query
    assert query.endswith("> 0.75")
