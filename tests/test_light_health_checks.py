"""Health checks must not start an interpreter for one HTTP request; see docs/adr/light_health_checks_adr.md."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

STACKS = Path(__file__).resolve().parents[1] / "stacks"
INTERPRETER = re.compile(r"(^|[\s/])(python3?|node)(\s|$)")
# Not on the manager, or they test more than one HTTP answer.
ALLOWED = {
    ("apps/health-tracker.yml", "prediction"),
    ("hobby/olympus.yml", "olympus-bridge"),
    ("llms/speech.yml", "qwen3-asr"),
    ("main/messaging.yml", "rq-worker"),
    ("productivity/finance.yml", None),
    ("retrieval/web.yml", "firecrawl-api"),
    ("vision/generation.yml", None),
}


def _checks() -> list[tuple[str, str, dict]]:
    found = []
    for path in sorted(STACKS.rglob("*.yml")):
        if {"configs", "tests"} & set(path.relative_to(STACKS).parts):
            continue
        services = (yaml.safe_load(path.read_text(encoding="utf-8")) or {}).get("services") or {}
        for name, service in services.items():
            check = (service or {}).get("healthcheck") or {}
            if check.get("test"):
                found.append((path.relative_to(STACKS).as_posix(), name, check))
    return found


def _command(check: dict) -> str:
    test = check["test"]
    return test if isinstance(test, str) else " ".join(str(part) for part in test)


def test_no_new_check_starts_an_interpreter() -> None:
    offenders = [
        (stack, name)
        for stack, name, check in _checks()
        if INTERPRETER.search(_command(check)) and not {(stack, name), (stack, None)} & ALLOWED
    ]
    assert offenders == []


@pytest.mark.parametrize("check", [c for *_, c in _checks() if "/dev/tcp/" in _command(c) and "printf" in _command(c)])
def test_bash_checks_require_status_200(check: dict) -> None:
    command = _command(check)
    # Compose turns $$ into $; a single $ would be replaced at deploy time and the check would always fail.
    assert '[ "$$status" = 200 ]' in command
    assert command.count("\\r\\n") >= 2


@pytest.mark.parametrize("name", ["studio", "meta"])
def test_supabase_is_checked_every_30_seconds(name: str) -> None:
    services = yaml.safe_load((STACKS / "apps" / "supabase.yml").read_text(encoding="utf-8"))["services"]
    assert services[name]["healthcheck"]["interval"] == "30s"
