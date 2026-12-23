"""Contract tests for the LM Studio (delta-flyer) LiteLLM model entry.

Decision record: docs/adr/litellm_lmstudio_delta_flyer_adr.md.
"""

import shlex
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).parents[1]
CONFIG = ROOT / "stacks/llms/configs/litellm/config.yaml"
STACK = ROOT / "stacks/llms/governance.yml"
ENTRY_NAME = "qwen4-35b-a3b-lmstudio"
SECRET = "litellm_lmstudio_delta_flyer_api_key"
BASE_VAR = "LMSTUDIO_DELTA_FLYER_API_BASE"
KEY_VAR = "LMSTUDIO_DELTA_FLYER_API_KEY"
SH = shutil.which("sh")


def _entry() -> dict:
    models = yaml.safe_load(CONFIG.read_text())["model_list"]
    matches = [m for m in models if m["model_name"] == ENTRY_NAME]
    assert len(matches) == 1, f"expected exactly one {ENTRY_NAME} entry"
    return matches[0]


def test_entry_targets_the_lmstudio_model_id():
    assert _entry()["litellm_params"]["model"] == "openai/qwen4-35b-a3b@iq2_xxs"


def test_endpoint_and_token_come_from_the_environment_only():
    params = _entry()["litellm_params"]
    assert params["api_base"] == "os.environ/LMSTUDIO_DELTA_FLYER_API_BASE"
    assert params["api_key"] == "os.environ/LMSTUDIO_DELTA_FLYER_API_KEY"


def test_background_health_probe_stays_off():
    assert _entry()["model_info"]["disable_background_health_check"] is True


def test_every_endpoint_or_credential_value_is_an_environment_reference():
    params = _entry()["litellm_params"]
    for key in ("api_base", "api_key"):
        assert params[key].startswith("os.environ/"), key
    assert set(params) <= {"model", "api_base", "api_key", "timeout"}


def test_no_literal_host_or_token_in_the_entry():
    rendered = yaml.safe_dump(_entry())
    assert "ts.net" not in rendered
    assert "sk-lm-" not in rendered
    assert "delta-flyer" not in rendered


def _stack() -> dict:
    return yaml.safe_load(STACK.read_text(encoding="utf-8"))


def _service() -> dict:
    return _stack()["services"]["litellm"]


def test_stack_requires_the_endpoint_variable_without_a_default():
    """An unset endpoint fails the render instead of reaching the default OpenAI base."""
    env = _service()["environment"]
    assert f"{BASE_VAR}=${{{BASE_VAR}?err}}" in env


def test_token_travels_as_a_swarm_secret_never_as_environment_or_argument():
    service = _service()
    mounted = [s for s in service["secrets"] if s["source"] == SECRET]
    assert mounted == [{"source": SECRET, "target": SECRET}]
    assert not [e for e in service["environment"] if e.startswith(f"{KEY_VAR}=")]
    declared = _stack()["secrets"][SECRET]
    assert declared["file"] == "../../secrets/litellm/lmstudio_delta_flyer_api_key"
    assert declared["name"] == f"{SECRET}-${{CONFIG_VERSION:-0}}"


def _entrypoint_script(secret_file: Path, mcp_file: Path) -> str:
    """The real entrypoint block with secret paths redirected and the final exec replaced."""
    script = _service()["command"][0].replace("$$", "$")
    script = script.replace(f"/run/secrets/{SECRET}", shlex.quote(secret_file.as_posix()))
    script = script.replace(
        "/run/secrets/litellm_mcp_gateway_oidc_client_secret", shlex.quote(mcp_file.as_posix())
    )
    marker = "exec docker/prod_entrypoint.sh --config /app/config/config.yaml"
    assert marker in script
    return script.replace(marker, 'echo "started key_len=${#LMSTUDIO_DELTA_FLYER_API_KEY}"')


def _run(tmp_path: Path, *, token: str | None, base: str | None) -> subprocess.CompletedProcess[str]:
    secret = tmp_path / "token"
    if token is not None:
        secret.write_text(token, encoding="utf-8")
    mcp = tmp_path / "mcp"
    mcp.write_text("x", encoding="utf-8")
    env = {"PATH": "/usr/bin:/bin"}
    if base is not None:
        env[BASE_VAR] = base
    return subprocess.run(
        [SH, "-c", _entrypoint_script(secret, mcp)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


needs_sh = pytest.mark.skipif(SH is None, reason="POSIX sh required")


@needs_sh
def test_entrypoint_starts_with_a_token_and_an_https_base(tmp_path):
    result = _run(tmp_path, token="sk-lm-test-value", base="https://example.invalid:1234/v1")
    assert result.returncode == 0
    assert "started key_len=16" in result.stdout
    assert "sk-lm-test-value" not in result.stdout + result.stderr


@needs_sh
@pytest.mark.parametrize(
    ("token", "base", "reason"),
    [
        ("", "https://example.invalid:1234/v1", "empty token"),
        (None, "https://example.invalid:1234/v1", "missing token file"),
        ("sk-lm-test-value", None, "unset base"),
        ("sk-lm-test-value", "", "empty base"),
        ("sk-lm-test-value", "http://example.invalid:1234/v1", "plain http base"),
        ("sk-lm-test-value", "https://example.invalid:1234", "base without /v1"),
        ("   ", "https://example.invalid:1234/v1", "whitespace-only token"),
        ("sk-lm-test value", "https://example.invalid:1234/v1", "token containing whitespace"),
        ("sk-lm-test-value", "https:///v1", "empty host"),
        ("sk-lm-test-value", "https://exa mple.invalid/v1", "whitespace in base"),
    ],
)
def test_entrypoint_refuses_to_start_on_missing_or_malformed_input(tmp_path, token, base, reason):
    result = _run(tmp_path, token=token, base=base)
    assert result.returncode == 78, reason
    assert "started" not in result.stdout, reason
    assert "sk-lm-test-value" not in result.stdout + result.stderr, reason
