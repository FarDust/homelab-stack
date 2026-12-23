"""Contract tests for the LM Studio (delta-flyer) LiteLLM model entry.

Decision record: docs/adr/litellm_lmstudio_delta_flyer_adr.md.
"""

from pathlib import Path

import yaml

ROOT = Path(__file__).parents[1]
CONFIG = ROOT / "stacks/llms/configs/litellm/config.yaml"
ENTRY_NAME = "qwen4-35b-a3b-lmstudio"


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
