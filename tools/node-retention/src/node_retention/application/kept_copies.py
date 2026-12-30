"""Old copies that stay only because of the owner's list, for the page where the owner decides.

Decision record: docs/adr/protected_data_list_adr.md.
"""

from __future__ import annotations

from collections.abc import Iterable

from pydantic import BaseModel, ConfigDict

from node_retention.domain.models import Skipped


class KeptCopy(BaseModel):
    model_config = ConfigDict(frozen=True)

    path: str
    size_bytes: int
    group: str
    label: str
    decided_by: str
    last_used_ts: float


class KeptCopies(BaseModel):
    model_config = ConfigDict(frozen=True)

    schema_version: int = 1
    host: str
    observed_ts: float
    copies: list[KeptCopy]


def kept_for_owner(skipped: Iterable[Skipped]) -> list[KeptCopy]:
    """Largest first. An entry still inside its rule's idle window has no `last_used_ts` and is not old."""
    rows = [
        KeptCopy(
            path=s.path, size_bytes=s.size_bytes, group=s.protected.group, label=s.protected.label,
            decided_by=s.protected.path, last_used_ts=s.last_used_ts,
        )
        for s in skipped
        if s.protected is not None and s.last_used_ts is not None
    ]
    return sorted(rows, key=lambda row: (-row.size_bytes, row.path))
