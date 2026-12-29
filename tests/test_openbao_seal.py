"""Seal alerts and the prepared seal configuration; see docs/adr/openbao_auto_unseal_adr.md."""

from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
CONFIGS = ROOT / "stacks" / "main" / "configs"
ALERTING = CONFIGS / "grafana" / "provisioning" / "alerting" / "behavioral_rules.yml"
TARGETS = ROOT / "examples" / "homelab-private" / "stacks" / "main" / "configs" / "prometheus" / "ingress_blackbox_targets.yaml.example"


def _yaml(path: Path):
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def test_every_probe_the_rules_read_has_an_example_target_and_a_module() -> None:
    rules = (CONFIGS / "prometheus" / "alert.rules").read_text(encoding="utf-8")
    modules = _yaml(CONFIGS / "blackbox" / "blackbox.yml")["modules"]
    targets = {t["labels"]["probe"]: t for t in _yaml(TARGETS)}
    for probe in ("openbao_seal", "trust_agent_health"):
        assert f'probe="{probe}"' in rules
        assert targets[probe]["labels"]["module"] in modules
    assert "sealedcode=299" in targets["openbao_seal"]["targets"][0]
    assert modules["openbao_unsealed"]["http"]["valid_status_codes"] == [200]


def test_grafana_sends_the_states_that_promtool_tests() -> None:
    (group,) = [g for g in _yaml(ALERTING)["groups"] if g["name"] == "OpenBao seal alerts"]
    rules = {rule["uid"]: rule for rule in group["rules"] if rule["uid"] != "openbao_unsealer_acted"}
    recorded = {r["record"] for g in _yaml(CONFIGS / "prometheus" / "alert.rules")["groups"] for r in g["rules"] if "record" in r}
    assert {"openbao_seal:probe:state", "openbao_seal:held:state", "trust_agent:custody:state"} <= recorded
    expected = {
        "openbao_sealed": ("openbao_seal:held:state == bool 0", "1m", "KeepLast"),
        "trust_agent_healthy_store_sealed": ("trust_agent:custody:state == bool 0", "1m", "KeepLast"),
        "openbao_seal_unknown": ("(openbao_seal:probe:state == bool -1) or (trust_agent:custody:state == bool -1)", "5m", "Alerting"),
    }
    assert set(rules) == set(expected)
    for uid, (expr, wait, no_data) in expected.items():
        rule = rules[uid]
        assert (rule["data"][0]["model"]["expr"], rule["for"], rule["noDataState"], rule["execErrState"]) == (expr, wait, no_data, no_data)
        assert rule["data"][1]["model"]["conditions"][0]["evaluator"] == {"params": [0], "type": "gt"}
        assert rule["labels"]["tier"] == "core"


def test_grafana_and_prometheus_say_the_same() -> None:
    """Grafana's text reaches the contact point; promtool tests the one in Prometheus."""
    prometheus = {r["alert"]: r for g in _yaml(CONFIGS / "prometheus" / "alert.rules")["groups"] for r in g["rules"] if "alert" in r}
    grafana = {r["uid"]: r for g in _yaml(ALERTING)["groups"] for r in g["rules"]}
    pairs = {
        "OpenBaoSealed": "openbao_sealed",
        "TrustAgentHealthyStoreSealed": "trust_agent_healthy_store_sealed",
        "OpenBaoSealUnknown": "openbao_seal_unknown",
    }
    texts = {name: prometheus[name]["annotations"]["description"] for name in pairs}
    # Grafana also reports a Prometheus that gives no answer.
    cause = "or the blackbox exporter"
    assert cause in texts["OpenBaoSealUnknown"]
    texts["OpenBaoSealUnknown"] = texts["OpenBaoSealUnknown"].replace(cause, "or Prometheus, the blackbox exporter")
    assert {name: grafana[uid]["annotations"]["description"] for name, uid in pairs.items()} == texts
    assert "scale the unsealer to 0 first" in texts["OpenBaoSealed"]


def test_prepared_seal_configs_differ_from_the_live_one_only_in_the_seal() -> None:
    def body(name: str) -> str:
        lines = (CONFIGS / "openbao" / name).read_text(encoding="utf-8").splitlines()
        return "\n".join(line for line in lines if not line.startswith("#"))

    seal = 'seal "static" {\n  current_key_id = "openbao-seal-1"\n  current_key    = "file:///run/secrets/openbao_static_seal_key"\n'
    live = body("config.hcl").strip()
    assert body("config.static-seal.hcl").replace(seal + "}\n\n", "").strip() == live
    assert body("config.static-seal-rollback.hcl").replace(seal + '  disabled       = "true"\n}\n\n', "").strip() == live


def test_the_unsealer_ships_switched_off_and_without_a_way_in() -> None:
    stack = _yaml(ROOT / "stacks" / "main" / "openbao-unsealer.yml")
    service = stack["services"]["openbao-unsealer"]
    assert service["deploy"]["replicas"] == "${OPENBAO_UNSEALER_REPLICAS:-0}"
    assert "OPENBAO_UNSEALER_ENABLED=${OPENBAO_UNSEALER_ENABLED:-false}" in service["environment"]
    assert stack["secrets"]["openbao_unsealer_input"]["file"].endswith(":-./configs/openbao-unsealer/off.txt}")
    assert "ports" not in service and "labels" not in service["deploy"]


def test_the_unsealer_rule_reads_the_log_of_the_stack_that_ships() -> None:
    (rule,) = [r for g in _yaml(ALERTING)["groups"] for r in g["rules"] if r["uid"] == "openbao_unsealer_acted"]
    assert 'service_name="main-openbao-unsealer_openbao-unsealer"' in rule["data"][0]["model"]["expr"]
    assert rule["labels"]["tier"] == "core"
