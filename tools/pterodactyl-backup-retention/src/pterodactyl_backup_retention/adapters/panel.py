"""Panel client API adapter (backups of one server)."""

from __future__ import annotations

from datetime import datetime

import httpx
from pydantic import BaseModel, ConfigDict, SecretStr

from pterodactyl_backup_retention.domain import Backup, RetentionError


class _Attributes(BaseModel):
    model_config = ConfigDict(extra="ignore")
    uuid: str
    bytes: int
    created_at: datetime
    completed_at: datetime | None
    is_successful: bool
    is_locked: bool


class _Item(BaseModel):
    model_config = ConfigDict(extra="ignore")
    attributes: _Attributes


class _Page(BaseModel):
    model_config = ConfigDict(extra="ignore")
    data: list[_Item]


class PanelClient:
    def __init__(
        self, base_url: str, server_id: str, key: SecretStr, transport: httpx.BaseTransport | None = None
    ) -> None:
        self._http = httpx.Client(
            base_url=f"{base_url.rstrip('/')}/api/client/servers/{server_id}",
            headers={"Authorization": f"Bearer {key.get_secret_value()}", "Accept": "application/json"},
            timeout=120,
            transport=transport,
        )

    def _request(self, method: str, path: str) -> httpx.Response:
        try:
            return self._http.request(method, path)
        except httpx.TransportError as exc:
            raise RetentionError(f"panel request {method} {path} failed: {type(exc).__name__}") from exc

    def list_backups(self) -> list[Backup]:
        response = self._request("GET", "/backups")
        if response.status_code != 200:
            raise RetentionError(f"panel backup list refused with HTTP {response.status_code}")
        page = _Page.model_validate(response.json())
        # The client API does not expose the storage adapter; the use case classifies by the GCS object.
        return [
            Backup(a.uuid, a.bytes, a.created_at, a.completed_at, a.is_successful, a.is_locked)
            for a in (i.attributes for i in page.data)
        ]

    def delete_backup(self, uuid: str) -> None:
        response = self._request("DELETE", f"/backups/{uuid}")
        # 404: the Panel removed the record itself after the listing.
        if response.status_code not in (204, 404):
            raise RetentionError(f"panel refused to delete backup {uuid}: HTTP {response.status_code}")
