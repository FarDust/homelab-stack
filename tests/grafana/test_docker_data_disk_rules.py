"""Free space of the storage node's Docker data disk pages before writes fail (issue 129).

Decision record: docs/adr/node_root_filesystem_alerts_adr.md
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

RULES = Path(__file__).parents[2] / "stacks/main/configs/grafana/provisioning/alerting/behavioral_rules.yml"


def _rules() -> dict[str, dict]:
    groups = yaml.safe_load(RULES.read_text(encoding="utf-8"))["groups"]
    return {rule["uid"]: rule for group in groups for rule in group["rules"]}


@pytest.mark.parametrize(
    ("uid", "bounds", "severity", "wait"),
    [
        ("docker_data_fs_low_free_bytes", ["< 25e9", ">= 10e9"], "warning", "30m"),
        ("docker_data_fs_critical_free_bytes", ["< 10e9"], "critical", "10m"),
    ],
)
def test_docker_data_disk_has_a_paged_rule(uid: str, bounds: list[str], severity: str, wait: str) -> None:
    rule = _rules()[uid]
    (query,) = [d["model"]["expr"] for d in rule["data"] if d["refId"] == "A"]
    assert query.count('mountpoint="/var/lib/docker"') == len(bounds)
    assert all(bound in query for bound in bounds)
    assert 'nodename="frost-fang"' in query
    assert rule["labels"] == {"severity": severity, "tier": "core", "service": "host-resources"}
    assert rule["for"] == wait


@pytest.mark.parametrize(
    ("uid", "bound", "mountpoint"),
    [
        ("node_root_fs_emergency_free_bytes", "< 2.5e9", "/"),
        ("docker_data_fs_emergency_free_bytes", "< 5e9", "/var/lib/docker"),
        ("docker_data_fs_exhausted_free_bytes", "< 2e9", "/var/lib/docker"),
    ],
)
def test_a_disk_that_fills_in_minutes_pages_after_one(uid: str, bound: str, mountpoint: str) -> None:
    rule = _rules()[uid]
    (query,) = [d["model"]["expr"] for d in rule["data"] if d["refId"] == "A"]
    assert bound in query and f'mountpoint="{mountpoint}"' in query
    assert rule["labels"] == {"severity": "critical", "tier": "core", "service": "host-resources"}
    assert rule["for"] == "1m"


def test_a_full_disk_still_fires() -> None:
    """The threshold is above -1, not 0, so a disk with 0 bytes free is an alert and not a normal value."""
    for uid in (
        "docker_data_fs_low_free_bytes",
        "docker_data_fs_critical_free_bytes",
        "docker_data_fs_emergency_free_bytes",
        "docker_data_fs_exhausted_free_bytes",
        "node_root_fs_emergency_free_bytes",
    ):
        (condition,) = [d["model"] for d in _rules()[uid]["data"] if d["refId"] == "C"]
        (evaluator,) = [c["evaluator"] for c in condition["conditions"]]
        assert evaluator == {"params": [-1], "type": "gt"}


def test_rule_uids_are_unique() -> None:
    groups = yaml.safe_load(RULES.read_text(encoding="utf-8"))["groups"]
    uids = [rule["uid"] for group in groups for rule in group["rules"]]
    assert len(uids) == len(set(uids))
