"""Grafana rule ingress_probe_down must fire when a probe fails.

The old A = probe_success == 0 with C = gt 0 never fired: a failing probe yields 0 and 0 > 0 is
false.
"""

from __future__ import annotations

from pathlib import Path

import yaml

RULES = Path(__file__).resolve().parents[2] / "stacks/main/configs/grafana/provisioning/alerting/behavioral_rules.yml"


def rule(uid: str) -> dict:
    data = yaml.safe_load(RULES.read_text(encoding="utf-8"))
    for group in data["groups"]:
        for item in group["rules"]:
            if item["uid"] == uid:
                return item
    raise AssertionError(f"rule {uid} not found in {RULES}")


def query(item: dict, ref: str) -> dict:
    return next(d for d in item["data"] if d["refId"] == ref)


def fires(item: dict, probe_success: float) -> bool:
    evaluator = query(item, "C")["model"]["conditions"][0]["evaluator"]
    threshold = evaluator["params"][0]
    return {"gt": probe_success > threshold, "lt": probe_success < threshold}[evaluator["type"]]


def test_query_returns_raw_probe_success_or_configured_tunnel_scrape_failure():
    expr = query(rule("ingress_probe_down"), "A")["model"]["expr"]
    fail = 'up{job="blackbox",monitor_group="ingress_control_plane",probe="desktop_tunnel_health"} == 0'
    assert 'probe_success{job="blackbox",monitor_group="ingress_control_plane"}' in expr
    assert f"unless on (job, instance, probe)\n    ({fail})" in expr
    assert f"or ({fail})" in expr
    assert "absent(" not in expr
    groups = yaml.safe_load((RULES.parents[6] / "stacks/main/configs/prometheus/alert.rules").read_text(encoding="utf-8"))["groups"]
    (safety_net,) = [entry for group in groups for entry in group["rules"] if entry.get("alert") == "IngressControlPlaneProbeDown"]
    compact = lambda value: "".join(value.split())
    assert compact(safety_net["expr"]) == compact(f"({expr}) == 0")


def test_failing_probe_fires_and_healthy_probe_does_not():
    item = rule("ingress_probe_down")
    assert fires(item, 0.0)
    assert not fires(item, 1.0)


def test_condition_and_states_unchanged():
    item = rule("ingress_probe_down")
    assert item["condition"] == "C"
    assert (item["noDataState"], item["execErrState"], item["for"]) == ("OK", "OK", "2m")


def test_optional_desktop_tunnel_checks_backend_readiness_and_ipv4():
    root = RULES.parents[6]
    modules = yaml.safe_load(
        (root / "stacks/main/configs/blackbox/blackbox.yml").read_text(encoding="utf-8")
    )["modules"]
    probe = modules["desktop_tunnel_health"]["http"]
    assert probe["preferred_ip_protocol"] == "ip4"
    assert probe["ip_protocol_fallback"] is False
    assert probe["valid_status_codes"] == [200]
    assert probe["follow_redirects"] is False
    assert probe["fail_if_not_ssl"] is True
    import re

    checks = probe["fail_if_body_not_matches_regexp"]
    healthy = '{"status":"ok","runtime":"desktop","openCodeRunning":true,"isOpenCodeReady":true}'
    assert all(re.search(pattern, healthy) for pattern in checks)
    for failed in (
        healthy.replace('"isOpenCodeReady":true', '"isOpenCodeReady":false'),
        healthy.replace('"openCodeRunning":true', '"openCodeRunning":false'),
        '{"status":"ok"}',
        '<html>sign in</html>',
    ):
        assert not all(re.search(pattern, failed) for pattern in checks)
    targets = yaml.safe_load(
        (root / "examples/homelab-private/stacks/main/configs/prometheus/ingress_blackbox_targets.yaml.example").read_text(encoding="utf-8")
    )
    (target,) = [item for item in targets if item["labels"]["probe"] == "desktop_tunnel_health"]
    assert target["labels"]["monitor_group"] == "ingress_control_plane"
    assert target["labels"]["module"] == "desktop_tunnel_health"
    assert target["targets"] == ["https://desktop-tunnel.example.com/health"]
    assert fires(rule("ingress_probe_down"), 0.0)
    assert not fires(rule("ingress_probe_down"), 1.0)
