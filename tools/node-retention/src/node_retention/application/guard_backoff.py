"""Back-off for a root floor that pruning cannot recover.

Decision record: docs/adr/node_disk_retention_adr.md, "Guard back-off". The record only delays the guard's own
full run; the scheduled `apply` timer and a further drop of free space still prune.
"""

from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel, ConfigDict, ValidationError

from node_retention.config import Settings

STATE_NAME = "guard-futile.json"
# A plan that offers less than this on the floor's filesystem cannot move the floor.
NEGLIGIBLE_BYTES = 64 * 1024**2
# This close to a full filesystem every guard run tries again.
EMERGENCY_BYTES = 2 * 1024**3


class FutileRun(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    at: float
    root_free_bytes: int
    floor_bytes: int


def _path(settings: Settings) -> Path:
    return settings.state_dir / STATE_NAME


def holds_back(settings: Settings, *, free: int, now: float) -> str | None:
    """Why a full run is pointless now, or None when it is due. An unreadable record never holds a run back."""
    if free < EMERGENCY_BYTES:
        return None
    try:
        last = FutileRun.model_validate_json(_path(settings).read_text(encoding="utf-8"))
    except (FileNotFoundError, ValidationError):
        return None
    age = now - last.at
    if last.floor_bytes != settings.floor_bytes or not 0 <= age < settings.guard_futile_backoff_hours * 3600:
        return None
    if free < last.root_free_bytes - settings.guard_futile_drop_mib * 1024**2:
        return None
    return (
        f"the run {age / 3600:.1f} h ago had nothing to free on the floor's filesystem; next full run after "
        f"{settings.guard_futile_backoff_hours:g} h or a further {settings.guard_futile_drop_mib} MiB drop"
    )


def record(settings: Settings, *, reclaimable: int, free_after: int, now: float, failed: bool) -> None:
    """Remember a run that could not help; forget it as soon as a run can."""
    path = _path(settings)
    if failed or free_after >= settings.floor_bytes or reclaimable >= NEGLIGIBLE_BYTES:
        path.unlink(missing_ok=True)
        return
    settings.state_dir.mkdir(parents=True, exist_ok=True)
    run = FutileRun(at=now, root_free_bytes=free_after, floor_bytes=settings.floor_bytes)
    path.write_text(run.model_dump_json(), encoding="utf-8")
