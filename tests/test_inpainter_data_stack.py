"""Contract for the Inpainter Data API runtime configuration."""

import json
from pathlib import Path

import yaml


STACK = Path(__file__).parents[1] / "stacks/apps/inpainter-data.yml"


def test_asyncpg_uses_the_image_ca_bundle_with_the_managed_dsn() -> None:
    service = yaml.safe_load(STACK.read_text(encoding="utf-8"))["services"]["api"]
    environment = service["environment"]

    assert environment["PGSSLROOTCERT"] == "/etc/ssl/certs/ca-certificates.crt"
    assert environment["INPAINTER_DATA_DATABASE_DSN_FILE"] == "/run/secrets/inpainter_data_db_dsn"
    assert "PGSSLMODE" not in environment


def test_original_store_identity_stays_in_scoped_external_mounts():
    stack = yaml.safe_load(STACK.read_text(encoding="utf-8"))
    service = stack["services"]["api"]
    config = json.loads(service["environment"]["INPAINTER_DATA_RUSTFS"])
    assert config["bucket"] == "${INPAINTER_DATA_S3_BUCKET:?required}"
    assert config["endpoint"] == "${INPAINTER_DATA_S3_ENDPOINT:?required}"
    for kind in ("access", "secret"):
        name = f"inpainter_data_s3_{kind}"
        assert config[f"{kind}_key_file"] == f"/run/secrets/{name}"
        assert stack["secrets"][name]["external"] is True
        assert {"source": name, "target": name, "uid": "10001", "mode": 0o400} in service["secrets"]
    assert "traefik.enable=${INPAINTER_DATA_ROUTE_ENABLED:-false}" in service["deploy"]["labels"]


def test_delegation_keeps_machine_issuer_out_of_sync_and_binds_separate_secrets():
    stack = yaml.safe_load(STACK.read_text(encoding="utf-8"))
    service = stack["services"]["api"]
    env = service["environment"]
    assert json.loads(env["INPAINTER_DATA_DELEGATION_ISSUER"]) == {
        "issuer": "${INPAINTER_DATA_READER_ISSUER:?required}",
        "audience": "inpainter-data",
    }
    assert json.loads(env["INPAINTER_DATA_ISSUERS"]) == [
        {"issuer": "https://idp.${LOCAL_DOMAIN?err}/realms/sigilcore", "audience": "inpainter-data"}
    ]
    for role, suffix in (("reader", "FILE"), ("owner", "OWNER_FILE")):
        name = f"inpainter_data_{role}"
        assert env[f"INPAINTER_DATA_DELEGATION_{suffix}"] == f"/run/secrets/{name}"
        assert stack["secrets"][name] == {
            "external": True,
            "name": name + "_v${INPAINTER_DATA_" + role.upper() + "_VERSION:?required}",
        }
        assert {"source": name, "target": name, "uid": "10001", "mode": 0o400} in service["secrets"]
    assert "ports" not in service
