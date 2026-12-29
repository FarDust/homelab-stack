"""Qdrant starts only with the key of its secret; as decided in docs/adr/qdrant_api_key_from_secret_adr.md."""

import re
import subprocess
from pathlib import Path

import pytest
import yaml

STACK = Path(__file__).resolve().parents[1] / "stacks" / "main" / "storage.yml"
SECRET = "/run/secrets/qdrant_api_key"


@pytest.fixture
def service() -> dict:
    return yaml.safe_load(STACK.read_text(encoding="utf-8"))["services"]["qdrant"]


def start(service: dict, tmp_path: Path, secret: str | None) -> subprocess.CompletedProcess[str]:
    """Run the start command with a stand-in for the entrypoint of the image."""
    path = tmp_path / "key"
    if secret is not None:
        path.write_text(secret, encoding="utf-8", newline="")
    entrypoint = tmp_path / "entrypoint.sh"
    stand_in = '#!/usr/bin/env bash\nprintf "[%s]" "$QDRANT__SERVICE__API_KEY"\n'
    entrypoint.write_text(stand_in, encoding="utf-8", newline="")
    entrypoint.chmod(0o755)
    *shell, script = service["entrypoint"]
    assert SECRET in script
    # `docker stack deploy` replaces a single `$` with a value of its own.
    assert not re.search(r"(?<!\$)(\$\$)*\$(?!\$)", script), "every `$` of the script must be written as `$$`"
    script = script.replace("$$", "$").replace(SECRET, str(path))
    return subprocess.run([*shell, script], cwd=tmp_path, capture_output=True, text=True, check=False, timeout=30)


def test_the_key_of_the_secret_reaches_qdrant_without_its_newline(service, tmp_path):
    result = start(service, tmp_path, "synthetic-key\n")
    assert (result.returncode, result.stdout, result.stderr) == (0, "[synthetic-key]", "")


def test_the_image_entrypoint_replaces_the_shell(service):
    assert service["entrypoint"][-1].rstrip().splitlines()[-1] == "exec ./entrypoint.sh"


@pytest.mark.parametrize("secret", [None, "", "\n"])
def test_qdrant_does_not_start_without_a_key(service, tmp_path, secret):
    result = start(service, tmp_path, secret)
    assert result.returncode != 0
    assert result.stdout == ""


def test_the_definition_leaves_the_key_to_the_start_command(service):
    assert "qdrant_api_key" in service["secrets"]
    assert not [entry for entry in service["environment"] if "API_KEY" in entry]


def test_the_image_is_pinned(service):
    assert "@sha256:" in service["image"]
    assert ":latest" not in service["image"]


def test_anythingllm_gives_its_client_a_port_that_it_keeps():
    """The client library drops the default port of an https address and then calls 6333."""
    governance = STACK.parents[1] / "llms" / "governance.yml"
    service = yaml.safe_load(governance.read_text(encoding="utf-8"))["services"]["anythingllm"]
    assert "QDRANT_ENDPOINT=http://qdrant:6333" in service["environment"]
    assert "traefik" in service["networks"] and "traefik" in yaml.safe_load(STACK.read_text(encoding="utf-8"))["services"]["qdrant"]["networks"]
    assert "@sha256:" in service["image"]
