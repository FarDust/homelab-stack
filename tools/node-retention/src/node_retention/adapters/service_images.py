"""Swarm service images from the file a manager-capable job writes (tools/open-prs-feed)."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError

from node_retention.domain.images import ServiceImages
from node_retention.domain.ports import Clock


class _Feed(BaseModel):
    model_config = ConfigDict(extra="ignore")

    schema_version: Literal[1]
    generated_at: AwareDatetime
    service_refs: list[str] = Field(min_length=1)
    registry_digests: list[str]


class ServiceImagesFile:
    """Missing, stale, malformed or empty answers None (unknown), never an empty set."""

    def __init__(self, path: Path | None, max_age_s: float, clock: Clock) -> None:
        self._path = path
        self._max_age_s = max_age_s
        self._clock = clock

    def service_images(self) -> ServiceImages | None:
        if self._path is None:
            return None
        try:
            feed = _Feed.model_validate_json(self._path.read_bytes())
        except (OSError, ValidationError):
            return None
        # The age of the snapshot, not of the file: a copied or touched file does not make old facts fresh.
        age = self._clock.now() - feed.generated_at.timestamp()
        if age > self._max_age_s or age < -60:
            return None
        return ServiceImages(refs=frozenset(feed.service_refs), registry_digests=frozenset(feed.registry_digests))
