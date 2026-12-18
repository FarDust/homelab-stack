"""Bucket egress guard: the exporter is read-only, scoped, paused and free of identifiers.

Decision record: docs/adr/gcp_egress_guard_adr.md
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).parents[1]
MONITORING = ROOT / "stacks/main/monitoring.yml"
PROMETHEUS = ROOT / "stacks/main/configs/prometheus/prometheus.yml"
RULES = ROOT / "stacks/main/configs/prometheus/alert.rules"
METRIC = "storage.googleapis.com/network/sent_bytes_count"


def _stack() -> dict:
    return yaml.safe_load(MONITORING.read_text(encoding="utf-8"))


def _service() -> dict:
    return _stack()["services"]["gcp-egress-exporter"]


def test_exporter_reads_one_metric_of_one_bucket() -> None:
    command = _service()["command"]
    assert f"--monitoring.metrics-prefixes={METRIC}" in command
    assert [c for c in command if c.startswith("--monitoring.metrics-prefixes=")] == [f"--monitoring.metrics-prefixes={METRIC}"]
    filters = [c for c in command if c.startswith("--monitoring.filters=")]
    assert len(filters) == 1 and "resource.labels.bucket_name=" in filters[0] and "${GCP_EGRESS_BUCKET_NAME" in filters[0]
    assert "--monitoring.aggregate-deltas" in command


def test_exporter_is_paused_until_its_credential_exists_and_stays_off_ephemeral_nodes() -> None:
    deploy = _service()["deploy"]
    assert deploy["replicas"] == 0
    assert "node.labels.node.ephemeral != true" in deploy["placement"]["constraints"]
    assert deploy["resources"]["limits"]["memory"]


def test_credential_is_a_swarm_secret_file_not_an_environment_value() -> None:
    service = _service()
    assert any(s["source"] == "gcp_egress_exporter_credentials" for s in service["secrets"])
    assert "gcp_egress_exporter_credentials" in _stack()["secrets"]
    assert "GOOGLE_APPLICATION_CREDENTIALS=/run/secrets/gcp_egress_exporter_credentials" in service["environment"]
    assert not any(re.search(r"private_key|BEGIN ", item) for item in service["environment"])


def test_stack_text_holds_no_deployment_identifiers() -> None:
    text = MONITORING.read_text(encoding="utf-8")
    block = text[text.index("  gcp-egress-exporter:"): text.index("  blackbox-exporter:")]
    assert "${GCP_EGRESS_PROJECT_ID:-}" in block and "${GCP_EGRESS_BUCKET_NAME:-}" in block
    assert not re.search(r"--google\.project-ids=(?!\$\{)", block)


def test_scrape_job_matches_the_service_and_port() -> None:
    jobs = {j["job_name"]: j for j in yaml.safe_load(PROMETHEUS.read_text(encoding="utf-8"))["scrape_configs"]}
    job = jobs["gcp-egress-exporter"]
    assert job["dns_sd_configs"][0]["names"] == ["tasks.gcp-egress-exporter"]
    assert job["dns_sd_configs"][0]["port"] == 9255
    assert "--web.listen-address=:9255" in _service()["command"]


def test_alert_group_covers_daily_burst_and_exporter_down() -> None:
    groups = {g["name"]: g for g in yaml.safe_load(RULES.read_text(encoding="utf-8"))["groups"]}
    rules = {r["alert"]: r for r in groups["gcp-egress-guard"]["rules"]}
    assert set(rules) == {
        "GcpBucketEgressDailyHigh",
        "GcpBucketEgressBurst",
        "GcpEgressExporterScrapeFailing",
        "GcpEgressExporterScrapeStale",
        "GcpEgressMetricAbsent",
        "GcpEgressExporterDown",
    }
    assert "20 * 1024 * 1024 * 1024" in rules["GcpBucketEgressDailyHigh"]["expr"]
    assert "10 * 1024 * 1024 * 1024" in rules["GcpBucketEgressBurst"]["expr"]
    for name, rule in rules.items():
        severity = "info" if name == "GcpEgressMetricAbsent" else "warning"
        assert rule["labels"] == {"severity": severity, "tier": "maintenance"}


def test_scrape_does_not_honor_exporter_timestamps_and_failures_are_alerted() -> None:
    jobs = {j["job_name"]: j for j in yaml.safe_load(PROMETHEUS.read_text(encoding="utf-8"))["scrape_configs"]}
    assert jobs["gcp-egress-exporter"]["honor_timestamps"] is False
    groups = {g["name"]: g for g in yaml.safe_load(RULES.read_text(encoding="utf-8"))["groups"]}
    rules = {r["alert"]: r for r in groups["gcp-egress-guard"]["rules"]}
    assert "stackdriver_monitoring_last_scrape_error" in rules["GcpEgressExporterScrapeFailing"]["expr"]
    assert "stackdriver_monitoring_last_scrape_timestamp" in rules["GcpEgressExporterScrapeStale"]["expr"]
    for name in ("GcpBucketEgressDailyHigh", "GcpBucketEgressBurst"):
        assert "upper bound" in rules[name]["annotations"]["description"]
