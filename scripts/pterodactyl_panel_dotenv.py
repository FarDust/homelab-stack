#!/usr/bin/env -S uv run --python 3.13 --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["requests>=2.32", "typer>=0.12"]
# ///
"""Build a new Panel dotenv Swarm secret that restores the native S3/GCS backup driver.

The GCS HMAC is read from Trust Agent custody (admin bearer, GET /a2a/panel-hmac-custody)
into process memory and written to `docker secret create` on stdin. Nothing secret is
printed or logged. Decision record: docs/adr/pterodactyl_gcs_backup_proposal_adr.md.

Usage (on the Swarm manager):
  ssh frost-fang docker exec <panel-task> cat /app/.env.production | \
    uv run scripts/pterodactyl_panel_dotenv.py --secret-name <new-name>
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import requests
import typer

BACKUP_KEYS = (
    "APP_BACKUP_DRIVER",
    "AWS_DEFAULT_REGION",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_BACKUPS_BUCKET",
    "AWS_ENDPOINT",
    "AWS_USE_PATH_STYLE_ENDPOINT",
)

app = typer.Typer(add_completion=False, help=__doc__)


class ProvisionError(RuntimeError):
    """A step failed; the message never contains credential values."""


def _quote(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$")
    return f'"{escaped}"'


def _token(token_url: str, client_id: str, secret_file: Path) -> str:
    client_secret = secret_file.read_text().strip()
    if not client_secret:
        raise ProvisionError(f"client secret file is empty: {secret_file}")
    response = requests.post(
        token_url,
        data={"grant_type": "client_credentials", "client_id": client_id, "client_secret": client_secret},
        timeout=15,
    )
    if response.status_code != 200:
        raise ProvisionError(f"token request refused with HTTP {response.status_code}")
    return response.json()["access_token"]


def _hmac(base_url: str, token: str) -> tuple[str, str]:
    response = requests.get(
        f"{base_url.rstrip('/')}/a2a/panel-hmac-custody",
        headers={"Authorization": f"Bearer {token}"},
        timeout=30,
    )
    if response.status_code != 200:
        detail = response.json().get("error", "no detail") if response.headers.get("content-type", "").startswith("application/json") else "no detail"
        raise ProvisionError(f"custody retrieval refused with HTTP {response.status_code}: {detail}")
    body = response.json()
    try:
        return body["access_id"], body["secret"]
    except KeyError as exc:
        raise ProvisionError("custody response is missing a required field") from exc


@app.command()
def main(
    secret_name: str = typer.Option(..., help="New Swarm secret name, e.g. pterodactyl-panel-dotenv-20261215-v5"),
    bucket: str = typer.Option(..., envvar="PTERODACTYL_PANEL_STORAGE_BUCKET"),
    endpoint: str = typer.Option("https://storage.googleapis.com"),
    region: str = typer.Option("us-east-1", help="SigV4 signing region used by the GCS XML API proof"),
    trust_agent_url: str = typer.Option(..., envvar="CLUSTER_UTILS__TRUST_AGENT_URL"),
    token_url: str = typer.Option(..., envvar="CLUSTER_UTILS__KEYCLOAK_TOKEN_URL"),
    client_id: str = typer.Option("trust-agent"),
    client_secret_file: Path = typer.Option(Path("secrets/trust-agent/oidc_client_secret")),
) -> None:
    """Read the current dotenv on stdin, add the backup driver, create the new Swarm secret."""
    try:
        current = sys.stdin.read()
        lines = [ln for ln in current.splitlines() if ln.strip()]
        names = {ln.split("=", 1)[0] for ln in lines}
        for required in ("APP_KEY", "DB_PASSWORD"):
            if required not in names:
                raise ProvisionError(f"current dotenv on stdin lacks required key {required}")
        kept = [ln for ln in lines if ln.split("=", 1)[0] not in BACKUP_KEYS]
        access_id, secret = _hmac(trust_agent_url, _token(token_url, client_id, client_secret_file))
        added = [
            "APP_BACKUP_DRIVER=s3",
            f"AWS_DEFAULT_REGION={region}",
            f"AWS_ACCESS_KEY_ID={_quote(access_id)}",
            f"AWS_SECRET_ACCESS_KEY={_quote(secret)}",
            f"AWS_BACKUPS_BUCKET={bucket}",
            f"AWS_ENDPOINT={endpoint}",
            "AWS_USE_PATH_STYLE_ENDPOINT=true",
        ]
        payload = "\n".join([*kept, *added]) + "\n"
        created = subprocess.run(
            ["docker", "secret", "create", "--label", "purpose=pterodactyl-panel-dotenv", secret_name, "-"],
            input=payload.encode(),
            capture_output=True,
            check=False,
        )
        if created.returncode != 0:
            raise ProvisionError(f"docker secret create failed: {created.stderr.decode().strip()[:200]}")
    except (ProvisionError, requests.RequestException, KeyError, OSError) as exc:
        typer.echo(f"FAILED: {type(exc).__name__}: {exc}", err=True)
        raise typer.Exit(1) from exc
    typer.echo(f"created secret {secret_name}; keys: {', '.join(ln.split('=', 1)[0] for ln in [*kept, *added])}")


if __name__ == "__main__":
    app()
