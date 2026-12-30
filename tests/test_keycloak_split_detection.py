"""A split Keycloak pair must be seen even when readiness says all is well; see docs/adr/keycloak_split_detection_adr.md."""

from __future__ import annotations

import re
from pathlib import Path

import yaml

MAIN = Path(__file__).resolve().parents[1] / "stacks" / "main"


def _job() -> dict:
    config = yaml.safe_load((MAIN / "configs" / "prometheus" / "prometheus.yml").read_text(encoding="utf-8"))
    (job,) = [j for j in config["scrape_configs"] if j["job_name"] == "keycloak"]
    return job


def test_every_instance_is_scraped_on_the_management_port() -> None:
    (discovery,) = _job()["dns_sd_configs"]
    # tasks.<service> lists each instance; the plain service name would reach one of them at random.
    assert discovery["names"] == ["tasks.main-identity_keycloak"]
    assert discovery["port"] == 9000
    assert "KC_METRICS_ENABLED=true" in (MAIN / "keycloak-optimized" / "Dockerfile").read_text(encoding="utf-8")


def test_only_the_series_the_rules_read_are_stored() -> None:
    keep, drop = _job()["metric_relabel_configs"]
    assert (keep["action"], drop["action"]) == ("keep", "drop")
    for name in ("vendor_cluster_size", "http_server_requests_seconds_count"):
        assert re.fullmatch(keep["regex"], name)
    assert not re.fullmatch(keep["regex"], "vendor_memoryPool_Metaspace_usage_bytes")
    assert not re.fullmatch(drop["regex"], "http_server_requests_seconds_count;SERVER_ERROR")
    assert not re.fullmatch(drop["regex"], "vendor_cluster_size;")
    assert re.fullmatch(drop["regex"], "http_server_requests_seconds_count;SUCCESS")


def test_the_expected_cluster_size_is_the_replica_count() -> None:
    rules = (MAIN / "configs" / "prometheus" / "alert.rules").read_text(encoding="utf-8")
    (size,) = re.findall(r"vendor_cluster_size\{job=\"keycloak\"\}\) >= bool (\d+)", rules)
    stack = yaml.safe_load((MAIN / "identity.yml").read_text(encoding="utf-8"))
    assert stack["services"]["keycloak"]["deploy"]["replicas"] == int(size)
