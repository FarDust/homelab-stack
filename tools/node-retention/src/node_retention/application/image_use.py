"""When an image was last seen under a container on this node.

Docker keeps no last-use time, and CI containers run with `--rm`, so the guard notes the images of all present
containers every 10 minutes. "Not seen" means something only while the node was watched without a break: the record
carries the start of the unbroken watch, and a lost, unreadable or interrupted record starts a new one, which keeps
images until the watch is as long as the age gate. A container that starts and ends between two runs is not seen; the
cost is one more pull.
"""

from __future__ import annotations

import os
from pathlib import Path

from pydantic import BaseModel, ConfigDict, ValidationError

from node_retention.config import Settings

STATE_NAME = "image-use.json"
_KEEP_SECONDS = 90 * 86400.0
# The guard runs every 10 minutes; a few slow or failed runs do not break the watch.
_MAX_GAP_SECONDS = 2 * 3600.0


class ImageUse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    since: float
    updated: float
    seen: dict[str, float]

    def watched_for(self, now: float) -> float:
        """Seconds of unbroken watch up to now; 0 when the record is too old or comes from the future."""
        return now - self.since if 0 <= now - self.updated <= _MAX_GAP_SECONDS and self.since <= now else 0.0


def _path(settings: Settings) -> Path:
    return settings.state_dir / STATE_NAME


def load(settings: Settings) -> ImageUse | None:
    try:
        return ImageUse.model_validate_json(_path(settings).read_bytes())
    except (OSError, ValidationError):
        return None


def record(settings: Settings, image_ids: set[str], now: float) -> None:
    """Add the images in use now and drop entries too old to matter; a break in the watch restarts it."""
    old = load(settings)
    keep = max(_KEEP_SECONDS, settings.image_unused_days * 86400, settings.image_unused_pressure_days * 86400)
    kept = {i: ts for i, ts in old.seen.items() if 0 <= now - ts < keep} if old else {}
    use = ImageUse(
        since=old.since if old and old.watched_for(now) > 0 else now,
        updated=now,
        seen=kept | dict.fromkeys(image_ids, now),
    )
    settings.state_dir.mkdir(parents=True, exist_ok=True)
    tmp = _path(settings).with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(use.model_dump_json(), encoding="utf-8")
    tmp.replace(_path(settings))
