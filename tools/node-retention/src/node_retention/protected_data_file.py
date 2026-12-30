"""Reads the owner's list of protected data. Without a valid list nothing may be removed, so every problem is an error."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import NamedTuple

from pydantic import ValidationError

from node_retention.domain.errors import ProtectedDataListError
from node_retention.domain.protection import ProtectedData


class ProtectedDataList(NamedTuple):
    data: ProtectedData
    sha256: str

    def __str__(self) -> str:
        approved = self.data.approved
        return (
            f"list of protected data: schema {self.data.schema_version}, approved {approved.at.isoformat()} "
            f"(card {approved.card}), sha256 {self.sha256[:12]}"
        )


def read_protected_data(path: Path) -> ProtectedDataList:
    try:
        content = path.read_bytes()
        return ProtectedDataList(ProtectedData.model_validate_json(content), hashlib.sha256(content).hexdigest())
    except OSError as exc:
        raise ProtectedDataListError(f"the list of protected data {path} cannot be read, so nothing is removed: {exc}") from exc
    except ValidationError as exc:
        raise ProtectedDataListError(f"the list of protected data {path} is not valid, so nothing is removed: {exc}") from exc
