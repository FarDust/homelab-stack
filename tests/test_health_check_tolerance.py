"""Contract tests for docs/adr/health_check_tolerance_adr.md and the low-end answer limit."""

from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).parents[1]
MEASURED_STALL_S = 165  # 2026-12-23, 22:01:34Z to 22:04:19Z


def _seconds(value: str) -> int:
    assert value.endswith("s") and not value.endswith("ms")
    return int(value[:-1])


@pytest.mark.parametrize(
    ("stack", "name"),
    [
        ("stacks/apps/opengym.yml", "opengym-api"),
        ("stacks/apps/opengym.yml", "web"),
        ("stacks/hobby/olympus.yml", "olympus-bridge"),
        ("stacks/hobby/gaming.yml", "panel"),
        ("stacks/llms/governance.yml", "ollama-text-fallback"),
        ("stacks/productivity/finance.yml", "fireflyiii"),
    ],
)
def test_checks_outlast_the_measured_daemon_stall(stack: str, name: str) -> None:
    check = yaml.safe_load((ROOT / stack).read_text(encoding="utf-8"))["services"][name]["healthcheck"]
    assert _seconds(check["interval"]) * check["retries"] > MEASURED_STALL_S


def test_low_end_chat_answers_are_bounded() -> None:
    """2026-12-23: one answer without a token limit used the low-end CPU budget for about 45 minutes."""
    config = yaml.safe_load((ROOT / "stacks/llms/configs/litellm/config.yaml").read_text(encoding="utf-8"))
    routes = [m["litellm_params"] for m in config["model_list"] if m["model_name"] == "n8n-chat-low-end"]
    assert [r["max_tokens"] for r in routes] == [4096]
