"""A dated release of finished tmpfs trees; docs/adr/node_disk_retention_adr.md, "Released tmpfs trees (0.24.0)"."""

from __future__ import annotations

from datetime import timedelta
from typing import Annotated, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, StringConstraints, model_validator

MAX_LIFE = timedelta(days=14)

TreeName = Annotated[str, StringConstraints(pattern=r"^pc-full-[A-Za-z0-9_]{8}$")]
Commit = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{40}$")]


class TmpfsRelease(BaseModel):
    """What a person checked: every commit is stored elsewhere and every receipt is archived, as of `verified_at`, the time the check began."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    released_by: Annotated[str, StringConstraints(min_length=1)]
    receipts: Annotated[str, StringConstraints(min_length=1)]  # where the archived receipts are
    verified_at: AwareDatetime
    until: AwareDatetime
    trees: dict[TreeName, Commit]  # the commit each tree tested

    @model_validator(mode="after")
    def _short_lived(self) -> Self:
        if not self.verified_at < self.until <= self.verified_at + MAX_LIFE:
            raise ValueError(f"a release ends after its check and at most {MAX_LIFE.days} days later")
        return self

    def verified_ts(self, name: str, now: float) -> float | None:
        """When the tree was checked, or None when this release does not name it or is not in force."""
        in_force = self.verified_at.timestamp() <= now < self.until.timestamp()
        return self.verified_at.timestamp() if in_force and name in self.trees else None
