"""Rate windows must hold at least four scrapes; see docs/adr/monitoring_intervals_adr.md."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

CONFIGS = Path(__file__).resolve().parents[1] / "stacks" / "main" / "configs"
UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
FILES = [CONFIGS / "prometheus" / "alert.rules", *sorted((CONFIGS / "grafana" / "provisioning").rglob("*.yml")),
         *sorted((CONFIGS / "grafana" / "provisioning").rglob("*.json"))]


def _interval(job_name: str) -> int:
    config = yaml.safe_load((CONFIGS / "prometheus" / "prometheus.yml").read_text(encoding="utf-8"))
    (job,) = [j for j in config["scrape_configs"] if j["job_name"] == job_name]
    value = job.get("scrape_interval", config["global"]["scrape_interval"])
    return int(value[:-1]) * UNITS[value[-1]]


def _windows(prefix: str) -> list[tuple[str, int]]:
    # Selectors end at the first "}"; a subquery range such as [6m:1m] is not matched by design.
    pattern = re.compile(prefix + r"[a-z_]+(?:\{[^}]*\})?\[(\d+)([smhdw])\]")
    return [(path.name, int(n) * UNITS[unit]) for path in FILES for n, unit in pattern.findall(path.read_text(encoding="utf-8"))]


@pytest.mark.parametrize(("job", "prefix"), [("cadvisor", "container_"), ("traefik", "traefik_"), ("prometheus", "prometheus_")])
def test_every_window_holds_four_scrapes(job: str, prefix: str) -> None:
    windows = _windows(prefix)
    assert windows, prefix
    assert [w for w in windows if w[1] < 4 * _interval(job)] == []


def test_cadvisor_is_not_read_more_often_than_it_measures() -> None:
    services = yaml.safe_load((CONFIGS.parent / "monitoring.yml").read_text(encoding="utf-8"))["services"]
    (flag,) = [c for c in services["cadvisor"]["command"] if c.startswith("--housekeeping_interval=")]
    assert flag == f"--housekeeping_interval={_interval('cadvisor')}s"
