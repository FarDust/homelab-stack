"""Rate windows must hold at least four scrapes; see docs/adr/monitoring_intervals_adr.md."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml

CONFIGS = Path(__file__).resolve().parents[1] / "stacks" / "main" / "configs"
UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
FILES = [CONFIGS / "prometheus" / "alert.rules", *sorted((CONFIGS / "grafana" / "provisioning").rglob("*.yml")),
         *sorted((CONFIGS / "grafana" / "provisioning").rglob("*.json"))]


JOBS = [("cadvisor", "container_"), ("traefik", "traefik_"), ("prometheus", "prometheus_")]
DASHBOARDS = sorted((CONFIGS / "grafana" / "provisioning" / "dashboards").rglob("*.json"))
# Grafana's scrape interval when neither the query nor the data source sets one; ours does not.
GRAFANA_DEFAULT_STEP = 15


def _seconds(value: str) -> int:
    return int(value[:-1]) * UNITS[value[-1]]


def _interval(job_name: str) -> int:
    config = yaml.safe_load((CONFIGS / "prometheus" / "prometheus.yml").read_text(encoding="utf-8"))
    (job,) = [j for j in config["scrape_configs"] if j["job_name"] == job_name]
    return _seconds(job.get("scrape_interval", config["global"]["scrape_interval"]))


def _windows(prefix: str) -> list[tuple[str, int]]:
    # Selectors end at the first "}"; a subquery range such as [6m:1m] is not matched by design.
    pattern = re.compile(prefix + r"[a-z_]+(?:\{[^}]*\})?\[(\d+)([smhdw])\]")
    return [(path.name, int(n) * UNITS[unit]) for path in FILES for n, unit in pattern.findall(path.read_text(encoding="utf-8"))]


def _targets(panels: list[dict]) -> Iterator[tuple[str, dict]]:
    for panel in panels:
        yield from ((panel.get("title", ""), target) for target in panel.get("targets", []))
        yield from _targets(panel.get("panels", []))


def _shortest(name: str, target: dict, dashboard: dict) -> int:
    """Shortest window, in seconds, that a window variable can give this query."""
    step = _seconds(target.get("interval") or f"{GRAFANA_DEFAULT_STEP}s")
    if name == "__rate_interval":
        return 4 * step
    if name == "__interval":
        return step
    (variable,) = [v for v in dashboard["templating"]["list"] if v["name"] == name]
    choices = [option["value"] for option in variable["options"] if not option["value"].startswith("$")]
    choices += variable["query"].split(",")
    if variable["auto"]:
        choices.append(variable["auto_min"])
    return min(_seconds(choice) for choice in choices)


def _variable_windows(dashboard: dict, prefix: str) -> list[tuple[str, int]]:
    pattern = re.compile(r"\b" + prefix + r"[a-z_]+(?:\{[^}]*\})?\[\$\{?(\w+)\}?\]")
    return [(title, _shortest(name, target, dashboard)) for title, target in _targets(dashboard.get("panels", []))
            for name in pattern.findall(target.get("expr", ""))]


@pytest.mark.parametrize(("job", "prefix"), JOBS)
def test_every_window_holds_four_scrapes(job: str, prefix: str) -> None:
    windows = _windows(prefix)
    assert windows, prefix
    assert [w for w in windows if w[1] < 4 * _interval(job)] == []


@pytest.mark.parametrize(("job", "prefix"), JOBS)
def test_every_window_a_dashboard_can_choose_holds_four_scrapes(job: str, prefix: str) -> None:
    short = [(path.name, title, seconds) for path in DASHBOARDS
             for title, seconds in _variable_windows(json.loads(path.read_text(encoding="utf-8")), prefix)
             if seconds < 4 * _interval(job)]
    assert short == []


@pytest.mark.parametrize(("window", "step", "auto_min", "query", "seconds"), [
    ("$__rate_interval", None, "2m", "2m,5m", 60),
    ("$__rate_interval", "30s", "2m", "2m,5m", 120),
    ("$interval", None, "10s", "2m,5m", 10),
    ("$interval", None, "2m", "1m,5m", 60),
    ("${interval}", None, "2m", "2m,5m", 120),
])
def test_the_shortest_window_is_found(window: str, step: str | None, auto_min: str, query: str, seconds: int) -> None:
    target = {"expr": f'rate(container_fs_reads_total{{name=~"$stack"}}[{window}])'} | ({"interval": step} if step else {})
    variable = {"name": "interval", "auto": True, "auto_min": auto_min, "query": query, "options": []}
    dashboard = {"panels": [{"panels": [{"title": "p", "targets": [target]}]}], "templating": {"list": [variable]}}
    assert _variable_windows(dashboard, "container_") == [("p", seconds)]


def test_cadvisor_is_not_read_more_often_than_it_measures() -> None:
    services = yaml.safe_load((CONFIGS.parent / "monitoring.yml").read_text(encoding="utf-8"))["services"]
    (flag,) = [c for c in services["cadvisor"]["command"] if c.startswith("--housekeeping_interval=")]
    assert flag == f"--housekeeping_interval={_interval('cadvisor')}s"
