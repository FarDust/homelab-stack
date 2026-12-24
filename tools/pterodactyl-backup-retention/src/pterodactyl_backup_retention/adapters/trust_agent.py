"""Fetch the Panel client key from trust-agent custody as the dedicated consumer client."""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path

import httpx
from pydantic import SecretStr
from tenacity import Retrying, retry_if_exception_type, stop_after_attempt, wait_exponential

from pterodactyl_backup_retention.domain import RetentionError

TRANSIENT_STATUS = frozenset({502, 503, 504})
ATTEMPTS = 5


class TransientError(RetentionError):
    """A dependency is unavailable for now; asking again may succeed."""


def _send(step: str, send: Callable[[], httpx.Response]) -> httpx.Response:
    try:
        response = send()
    except httpx.TransportError as exc:
        raise TransientError(f"{step} failed: {type(exc).__name__}") from exc
    if response.status_code in TRANSIENT_STATUS:
        raise TransientError(f"{step} refused with HTTP {response.status_code}")
    if response.status_code != 200:
        raise RetentionError(f"{step} refused with HTTP {response.status_code}")
    return response


def _field(step: str, response: httpx.Response, name: str) -> str:
    try:
        value = response.json()[name]
    except (ValueError, KeyError, TypeError) as exc:
        raise RetentionError(f"{step} response lacks the {name} field") from exc
    if not isinstance(value, str) or not value:
        raise RetentionError(f"{step} response has an empty {name} field")
    return value


def fetch_client_key(
    *,
    token_url: str,
    client_id: str,
    client_secret_file: Path,
    trust_agent_url: str,
    transport: httpx.BaseTransport | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> SecretStr:
    """Return the key; short outages are retried for about a minute, the hourly timer covers longer ones."""
    client_secret = client_secret_file.read_text().strip()
    if not client_secret:
        raise RetentionError(f"client secret file is empty: {client_secret_file}")

    def attempt(http: httpx.Client) -> SecretStr:
        step = "keycloak token request"
        token = _send(
            step,
            lambda: http.post(
                token_url,
                data={"grant_type": "client_credentials", "client_id": client_id, "client_secret": client_secret},
            ),
        )
        bearer = _field(step, token, "access_token")
        step = "trust-agent client key retrieval"
        key = _send(
            step,
            lambda: http.get(
                f"{trust_agent_url.rstrip('/')}/a2a/pterodactyl-client-key-custody",
                headers={"Authorization": f"Bearer {bearer}"},
            ),
        )
        return SecretStr(_field(step, key, "key"))

    retrying = Retrying(
        stop=stop_after_attempt(ATTEMPTS),
        wait=wait_exponential(multiplier=5, max=40),
        retry=retry_if_exception_type(TransientError),
        sleep=sleep,
        reraise=True,
    )
    with httpx.Client(timeout=30, transport=transport) as http:
        try:
            return retrying(attempt, http)
        except TransientError as exc:
            raise RetentionError(
                f"{exc} after {ATTEMPTS} attempts; if trust-agent is healthy, check whether its secret store is sealed"
            ) from exc
