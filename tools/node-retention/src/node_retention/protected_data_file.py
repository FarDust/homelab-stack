"""Reads the owner's list of protected data. Without a valid list nothing may be removed, so every problem is an error."""

from __future__ import annotations

from pathlib import Path

from pydantic import ValidationError

from node_retention.domain.errors import ProtectedDataListError
from node_retention.domain.protection import ProtectedData


def read_protected_data(path: Path) -> ProtectedData:
    try:
        return ProtectedData.model_validate_json(path.read_bytes())
    except OSError as exc:
        raise ProtectedDataListError(f"the list of protected data {path} cannot be read, so nothing is removed: {exc}") from exc
    except ValidationError as exc:
        raise ProtectedDataListError(f"the list of protected data {path} is not valid, so nothing is removed: {exc}") from exc
