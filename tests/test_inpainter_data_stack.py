"""Contract for the Inpainter Data API runtime configuration."""

from pathlib import Path

import yaml


STACK = Path(__file__).parents[1] / "stacks/apps/inpainter-data.yml"


def test_asyncpg_uses_the_image_ca_bundle_with_the_managed_dsn() -> None:
    service = yaml.safe_load(STACK.read_text(encoding="utf-8"))["services"]["api"]
    environment = service["environment"]

    assert environment["PGSSLROOTCERT"] == "/etc/ssl/certs/ca-certificates.crt"
    assert environment["INPAINTER_DATA_DATABASE_DSN_FILE"] == "/run/secrets/inpainter_data_db_dsn"
    assert "PGSSLMODE" not in environment
