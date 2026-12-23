"""Fetch the Panel client key from trust-agent custody as the dedicated consumer client."""

from __future__ import annotations

from pathlib import Path

import httpx
from pydantic import SecretStr

from pterodactyl_backup_retention.domain import RetentionError


def fetch_client_key(*, token_url: str, client_id: str, client_secret_file: Path, trust_agent_url: str) -> SecretStr:
    client_secret = client_secret_file.read_text().strip()
    if not client_secret:
        raise RetentionError(f"client secret file is empty: {client_secret_file}")
    with httpx.Client(timeout=30) as http:
        token = http.post(
            token_url,
            data={"grant_type": "client_credentials", "client_id": client_id, "client_secret": client_secret},
        )
        if token.status_code != 200:
            raise RetentionError(f"keycloak token request refused with HTTP {token.status_code}")
        response = http.get(
            f"{trust_agent_url.rstrip('/')}/a2a/pterodactyl-client-key-custody",
            headers={"Authorization": f"Bearer {token.json()['access_token']}"},
        )
    if response.status_code != 200:
        raise RetentionError(f"trust-agent client key retrieval refused with HTTP {response.status_code}")
    try:
        return SecretStr(response.json()["key"])
    except KeyError as exc:
        raise RetentionError("trust-agent response lacks the key field") from exc
