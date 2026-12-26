"""The login alert must reach the broadcast channel without Alertmanager; see docs/adr/identity_login_alert_adr.md."""

from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
MAIN = ROOT / "stacks" / "main"
ALERTING = MAIN / "configs" / "grafana" / "provisioning" / "alerting"


def _yaml(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _rules() -> dict[str, dict]:
    groups = _yaml(ALERTING / "behavioral_rules.yml")["groups"]
    (group,) = [g for g in groups if g["name"] == "Identity login alerts"]
    return {rule["uid"]: rule for rule in group["rules"]}


def test_grafana_group_covers_login_tasks_and_alert_delivery() -> None:
    assert set(_rules()) == {"identity_login_unavailable", "identity_no_running_task", "alert_delivery_broken", "identity_redundancy_lost",
                           "identity_cluster_split", "identity_token_server_errors"}


def test_grafana_reads_the_states_that_promtool_tests() -> None:
    recorded = {
        rule["record"]
        for group in _yaml(MAIN / "configs" / "prometheus" / "alert.rules")["groups"]
        for rule in group["rules"]
        if "record" in rule
    }
    expected = {
        "identity_login_unavailable": ("identity_login:probe:state", "1m"),
        "identity_no_running_task": ("identity_login:tasks:state", "2m"),
        "alert_delivery_broken": ("alert_delivery:tasks:state", "5m"),
        "identity_cluster_split": ("identity_login:cluster:state", "3m"),
        "identity_token_server_errors": ("identity_login:token_errors:state", "1m"),
    }
    for uid in expected:
        rule = _rules()[uid]
        query, threshold = rule["data"]
        assert (query["model"]["expr"], rule["for"]) == expected[uid]
        assert query["model"]["expr"] in recorded
        assert threshold["model"]["conditions"][0]["evaluator"] == {"params": [1], "type": "lt"}


def test_watched_services_exist_in_their_stacks() -> None:
    rules = (MAIN / "configs" / "prometheus" / "alert.rules").read_text(encoding="utf-8")
    for stack, service in (
        ("identity", "keycloak"),
        ("identity", "keycloak-db"),
        ("identity-gateway", "oauth2-proxy"),
        ("logging", "alertmanager"),
        ("monitoring", "blackbox-exporter"),
    ):
        assert service in _yaml(MAIN / f"{stack}.yml")["services"]
        assert f'"service_name", "main-{stack}_{service}"' in rules


def test_missing_data_raises_the_alert() -> None:
    for uid, rule in _rules().items():
        # The spare-copy warning stays quiet without data: identity_no_running_task already reports that.
        expected = "OK" if uid == "identity_redundancy_lost" else "Alerting"
        assert (rule["noDataState"], rule["execErrState"]) == (expected, expected), uid


def test_rules_are_routed_to_the_broadcast_contact_point() -> None:
    (policy,) = _yaml(ALERTING / "notification_policies.yml")["policies"]
    broadcast = [r for r in policy["routes"] if r["receiver"] == "grafana-default-broadcast"]
    assert any(["tier", "=", "core"] in route["object_matchers"] for route in broadcast)
    assert all(rule["labels"]["tier"] == "core" for rule in _rules().values())


def test_login_probe_modules_check_the_answer_not_only_the_status() -> None:
    modules = _yaml(MAIN / "configs" / "blackbox" / "blackbox.yml")["modules"]
    assert modules["oidc_discovery"]["http"]["valid_status_codes"] == [200]
    assert modules["oidc_token_endpoint"]["http"]["valid_status_codes"] == [400]
    for name in ("oidc_discovery", "oidc_token_endpoint"):
        assert modules[name]["http"]["fail_if_body_not_matches_regexp"], name


def test_alertmanager_recovers_and_stays_off_the_ephemeral_node() -> None:
    deploy = _yaml(MAIN / "logging.yml")["services"]["alertmanager"]["deploy"]
    assert deploy["restart_policy"]["condition"] == "any"
    assert "max_attempts" not in deploy["restart_policy"]
    assert "node.labels.node.ephemeral != true" in deploy["placement"]["constraints"]


def test_blackbox_exporter_is_pinned() -> None:
    image = _yaml(MAIN / "monitoring.yml")["services"]["blackbox-exporter"]["image"]
    assert "@sha256:" in image and ":latest" not in image


def test_paused_egress_exporter_does_not_block_the_stack() -> None:
    source = _yaml(MAIN / "monitoring.yml")["secrets"]["gcp_egress_exporter_credentials"]["file"]
    default = source.removeprefix("${GCP_EGRESS_CREDENTIALS_FILE:-").removesuffix("}")
    assert (MAIN / default).read_text(encoding="utf-8").strip() == "{}"
    assert f"GCP_EGRESS_CREDENTIALS_FILE={default}" in (ROOT / ".env.example").read_text(encoding="utf-8")


def test_the_spare_copy_warning_does_not_claim_that_login_works() -> None:
    # During the split of 2026-12-24 this warning fired while signed-key logins failed.
    description = _rules()["identity_redundancy_lost"]["annotations"]["description"]
    assert "login still works" not in description
    assert "Test a login" in description
