"""The Minecraft backup rules treat missing data as an alert, so a healthy query must still return a value.

A plain comparison drops the series when it is false. With noDataState Alerting that fired both rules all the time.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

RULES = Path(__file__).resolve().parents[2] / "stacks/main/configs/grafana/provisioning/alerting/behavioral_rules.yml"
UIDS = ("pterodactyl_backup_stale", "pterodactyl_backup_retention_failed")


def rule(uid: str) -> dict:
    data = yaml.safe_load(RULES.read_text(encoding="utf-8"))
    return next(item for group in data["groups"] for item in group["rules"] if item["uid"] == uid)


@pytest.mark.parametrize("uid", UIDS)
def test_healthy_query_returns_zero_and_zero_does_not_fire(uid: str) -> None:
    item = rule(uid)
    query, condition = (entry["model"] for entry in item["data"])
    comparisons = re.findall(r"(?:[<>]=?|[!=]=)\s*(\w+)", query["expr"])
    assert comparisons and set(comparisons) == {"bool"}
    assert " or " not in query["expr"]
    evaluator = condition["conditions"][0]["evaluator"]
    assert (evaluator["type"], evaluator["params"]) == ("gt", [0])
    assert item["noDataState"] == "Alerting"
