"""Versioned JRA .agent-cache wire contract; liveness remains the existing ledger's concern."""

from pydantic import BaseModel, ConfigDict, Field


class CacheMarker(BaseModel):
    model_config = ConfigDict(frozen=True)

    owner: str = Field(min_length=1)
    release_requested: bool


def parse_cache_marker(text: str) -> CacheMarker:
    """Match JRA read_marker: exact keys, stripped values, last duplicate wins."""
    fields = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
    return CacheMarker(owner=fields.get("owner", "").strip(),
                       release_requested=fields.get("release", "").strip() == "requested")
