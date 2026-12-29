"""Snapshot of the images Swarm services use, read by node-retention before it removes an unused image."""

from __future__ import annotations

import json
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field


class ServiceImagesSnapshot(BaseModel):
    model_config = ConfigDict(frozen=True)

    generated_at: datetime
    services: int = Field(gt=0)
    service_refs: tuple[str, ...] = Field(min_length=1)
    registry_digests: tuple[str, ...]

    def render(self) -> bytes:
        body = {
            "schema_version": 1,
            "generated_at": self.generated_at.isoformat(),
            "services": self.services,
            "service_refs": list(self.service_refs),
            "registry_digests": list(self.registry_digests),
        }
        return (json.dumps(body, indent=1) + "\n").encode("utf-8")
