"""Every Gatus probe must reach the service as a client does, and must be able to fail.

Decision record: docs/adr/gatus_checks_must_fail_adr.md. The probes are generated from the Traefik routers by
scripts/gatus_probes.py; these tests keep the generated file current, require every router hostname to have a probe
(or a stated reason), and reject conditions that cannot fail.
"""

import json
import re
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).parents[1]
CONFIG = ROOT / "stacks/main/configs/gatus/config.yml"
PROBES = ROOT / "stacks/main/configs/gatus/probes.yml"
UPTIME = ROOT / "stacks/main/uptime.yml"
SCRIPT = ROOT / "scripts/gatus_probes.py"
ENDPOINTS = yaml.safe_load(CONFIG.read_text(encoding="utf-8"))["endpoints"]
DIAGNOSTIC = "diagnostic-internal-path"
PRIMARY = [e for e in ENDPOINTS if e["group"] != DIAGNOSTIC]
IDS = [f"{e['group']}/{e['name']}" for e in PRIMARY]


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["uv", "run", "--script", str(SCRIPT), *args], capture_output=True, text=True, check=False)


def test_generated_config_is_current() -> None:
    result = _run("check")
    assert result.returncode == 0, result.stderr


def test_every_router_hostname_has_a_probe_or_a_reason() -> None:
    coverage = json.loads(_run("coverage").stdout)
    known = set(coverage["probed"]) | set(coverage["excluded"])
    raw: set[str] = set()
    for stack in (ROOT / "stacks").glob("*/*.yml"):
        for rule in re.findall(r"traefik\.(?:http|tcp)\.routers\.[\w-]+\.rule=[^\n]*", stack.read_text(encoding="utf-8")):
            raw |= {re.sub(r"\$\{(\w+)[^}]*\}", r"${\1}", h) for h in re.findall(r"Host(?:SNI)?\(`([^`]+)`", rule)}
    assert raw - known == set(), "router hostnames without a probe"
    assert len(PRIMARY) > 50


@pytest.mark.parametrize("endpoint", PRIMARY, ids=IDS)
def test_primary_probe_goes_through_traefik_with_tls(endpoint: dict) -> None:
    assert re.match(r"(https|tls)://", endpoint["url"]), "primary probes use the client path, never tcp:// or an internal name"
    assert "[CERTIFICATE_EXPIRATION] > 72h" in endpoint["conditions"]


@pytest.mark.parametrize("endpoint", ENDPOINTS, ids=[f"{e['group']}/{e['name']}" for e in ENDPOINTS])
def test_probe_can_fail(endpoint: dict) -> None:
    conditions = endpoint["conditions"]
    assert "[CONNECTED] == true" in conditions
    assert any(c.startswith("[RESPONSE_TIME] <") for c in conditions)
    assert not any(c.replace(" ", "") == "[STATUS]==0" for c in conditions)
    match = re.fullmatch(r"(\d+)(ms|s)", endpoint["client"]["timeout"])
    assert match, "timeout must be an integer in ms or s"
    assert int(match[1]) / (1000 if match[2] == "ms" else 1) < 10


def test_diagnostic_internal_path_is_secondary() -> None:
    internal = [e for e in ENDPOINTS if e["url"].startswith("tcp://")]
    assert internal and all(e["group"] == DIAGNOSTIC for e in internal)


def test_postgres_probe_dials_the_traefik_entrypoint_port() -> None:
    postgres = next(e for e in PRIMARY if e["name"] == "postgres")
    assert postgres["url"].startswith("tls://postgres.${LOCAL_DOMAIN}:${INTERNAL_PORT}")
    env = {item.split("=", 1)[0]: item.split("=", 1)[1] for item in _gatus_service()["environment"]}
    assert env["INTERNAL_PORT"].startswith("${INTERNAL_PORT"), "INTERNAL_PORT is Traefik's TCP entrypoint, not the database port"


def _gatus_service() -> dict:
    return yaml.safe_load(UPTIME.read_text(encoding="utf-8"))["services"]["gatus"]


def test_gatus_declares_every_variable_the_probes_use() -> None:
    used = set(re.findall(r"\$\{(\w+)\}", "".join(e["url"] for e in ENDPOINTS)))
    declared = {item.split("=", 1)[0] for item in _gatus_service()["environment"]}
    assert used - declared == set()


def test_gatus_stays_off_the_ephemeral_node() -> None:
    constraints = _gatus_service()["deploy"]["placement"]["constraints"]
    assert "node.labels.node.ephemeral != true" in constraints


def test_default_http_probes_reject_a_404() -> None:
    root_404 = set(yaml.safe_load(PROBES.read_text(encoding="utf-8"))["root_404"])
    for e in PRIMARY:
        if e["url"].startswith("https://") and "[STATUS] < 500" in e["conditions"] and e["name"] not in root_404:
            assert "[STATUS] != 404" in e["conditions"], e["name"]
