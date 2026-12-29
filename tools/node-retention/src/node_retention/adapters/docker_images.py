"""Tagged image inventory, registry lookup and exact removal through the Docker CLI."""

from __future__ import annotations

import re
import subprocess
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, StrictStr, ValidationError

from node_retention.domain.errors import ImageLookupError
from node_retention.domain.images import ImageRecord
from node_retention.domain.rules import IMAGE_ID

_FORMAT = (
    '{"Id":{{json .Id}},"RepoTags":{{json .RepoTags}},"RepoDigests":{{json .RepoDigests}},"Size":{{json .Size}},'
    '"LastTagTime":{{json .Metadata.LastTagTime}}}'
)
_NO_SUCH_IMAGE = re.compile(r"^(?:error|error response from daemon): no such image: \S+$", re.IGNORECASE)
_DIGEST_REF = re.compile(r"^[^\s@-][^\s@]*@sha256:[0-9a-f]{64}$")
_REGISTRY_TIMEOUT_S = 40.0
_REGISTRY_BUDGET_S = 300.0


class _Row(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    Id: str = Field(pattern=IMAGE_ID.pattern)
    RepoTags: list[StrictStr] | None
    RepoDigests: list[StrictStr] | None
    Size: int = Field(ge=0, strict=True)
    LastTagTime: datetime | None


def stored_at(data_root: str, image_id: str) -> float | None:
    """When this node stored the image: Docker writes its config file when a pull, load or build stores it."""
    digest = image_id.removeprefix("sha256:")
    found = list(Path(data_root).glob(f"image/*/imagedb/content/sha256/{digest}"))
    if len(found) != 1:
        return None
    try:
        return found[0].stat().st_mtime
    except OSError:
        return None


def _arrival(data_root: str, row: _Row) -> float | None:
    """The later of storing and tagging. `LastTagTime` alone is not enough: a pull leaves it at the zero time."""
    stored = stored_at(data_root, row.Id)
    if stored is None:
        return None
    tagged = row.LastTagTime
    return max(stored, tagged.timestamp()) if tagged is not None and tagged.year > 1970 else stored


class TaggedImages:
    def __init__(self, binary: str, timeout_s: float, data_root: Callable[[], str]) -> None:
        self._bin = binary
        self._timeout = timeout_s
        self._data_root = data_root
        self._registry_left = _REGISTRY_BUDGET_S

    def _call(self, *args: str, timeout: float | None = None) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(
                [self._bin, *args], capture_output=True, text=True, timeout=timeout or self._timeout, check=False
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            raise ImageLookupError(f"docker {args[0]} {args[1]} could not run ({type(exc).__name__})") from exc

    def _inspect(self, ids: list[str]) -> dict[str, _Row]:
        """Details of the ids that still exist; an image removed since the listing is simply absent."""
        if not ids:
            return {}
        done = self._call("image", "inspect", "--format", _FORMAT, *ids)
        errors = [line.strip() for line in done.stderr.splitlines() if line.strip()]
        if done.returncode != 0 and not (errors and all(_NO_SUCH_IMAGE.match(line) for line in errors)):
            raise ImageLookupError(f"docker image inspect failed ({done.returncode}): {done.stderr.strip()[-200:]}")
        try:
            rows = [_Row.model_validate_json(line) for line in done.stdout.splitlines() if line.strip()]
        except ValidationError:
            raise ImageLookupError("docker image inspect returned an unexpected record") from None
        by_id = {row.Id: row for row in rows}
        if not set(by_id) <= set(ids) or (done.returncode == 0 and set(by_id) != set(ids)):
            raise ImageLookupError("docker image inspect did not return the requested ids")
        return by_id

    def tagged(self) -> list[ImageRecord]:
        done = self._call("image", "ls", "--no-trunc", "--quiet")
        ids = sorted(set(done.stdout.split()))
        if done.returncode != 0 or any(not IMAGE_ID.fullmatch(i) for i in ids):
            raise ImageLookupError(f"docker image list failed ({done.returncode})")
        root = self._data_root()
        return [
            ImageRecord(
                image_id=row.Id,
                tags=tuple(row.RepoTags),
                digests=tuple(row.RepoDigests or ()),
                size_bytes=row.Size,
                placed_at=_arrival(root, row),
            )
            for row in self._inspect(ids).values()
            if row.RepoTags
        ]

    def registry_has(self, digest_ref: str) -> bool:
        """Reads the manifest by digest with the caller's own login; any failure is "not confirmed".

        All questions of a run share one time budget, so a registry that does not answer cannot use up the run.
        """
        if not _DIGEST_REF.match(digest_ref) or self._registry_left <= 0:
            return False
        started = time.monotonic()
        try:
            limit = min(_REGISTRY_TIMEOUT_S, self._registry_left)
            return self._call("manifest", "inspect", digest_ref, timeout=limit).returncode == 0
        except ImageLookupError:
            return False
        finally:
            self._registry_left -= time.monotonic() - started

    def remove(self, image_id: str, refs: list[str], in_use: Callable[[str], bool]) -> bool:
        """Remove an image that has exactly the planned tags, never with force."""
        if not IMAGE_ID.fullmatch(image_id) or not refs or any(r.startswith("-") for r in refs):
            raise ImageLookupError("image removal requires the planned immutable ID and its tags")
        row = self._inspect([image_id]).get(image_id)
        if row is None or set(row.RepoTags or ()) != set(refs) or in_use(image_id):
            return False
        # Every other name first; tags of repositories go by name, digests never change their image.
        *others, last = refs
        removed: list[str] = []
        try:
            for ref in others:
                # Read again right before: a build may have moved the tag to a new image since.
                now = self._inspect([image_id]).get(image_id)
                if now is None or ref not in (now.RepoTags or ()):
                    return self._gone_or_restored(image_id, removed)
                # Noted before the call: Docker may finish a removal whose answer never arrives.
                removed.append(ref)
                if self._call("image", "rm", "--no-prune", ref).returncode != 0:
                    return self._gone_or_restored(image_id, removed)
            home = last.rsplit(":", 1)[0]
            for digest in row.RepoDigests or ():
                # A failure means it went with its tag, or Docker refused: the last step decides.
                if digest.split("@", 1)[0] != home:
                    self._call("image", "rm", "--no-prune", digest)
            now = self._inspect([image_id]).get(image_id)
            if now is None or now.RepoTags != [last]:
                return self._gone_or_restored(image_id, removed)
            # By id and without force: Docker refuses when anyone added another name or a container meanwhile, and a
            # tag that moved to a new image is not touched.
            removed.append(last)
            self._call("image", "rm", "--no-prune", image_id)
        except ImageLookupError as exc:
            try:
                self._gone_or_restored(image_id, removed)
            except ImageLookupError as second:
                raise ImageLookupError(f"{exc}; then: {second}") from exc
            raise
        return self._gone_or_restored(image_id, removed)

    def _gone_or_restored(self, image_id: str, removed: list[str]) -> bool:
        """True when the image is gone; otherwise give back the names this run took from it."""
        try:
            if self._inspect([image_id]).get(image_id) is None:
                return True
        except ImageLookupError as exc:
            names = ", ".join(removed) or "none"
            raise ImageLookupError(f"{exc}; names taken and not checked: {names}") from exc
        lost = [ref for ref in removed if not self._restored(image_id, ref)]
        if lost:
            raise ImageLookupError(f"image {image_id} stayed but these tags could not be restored: {', '.join(lost)}")
        return False

    def _restored(self, image_id: str, ref: str) -> bool:
        """The name exists, on this image or on a newer one, or was put back. Only a proven absence is filled: any
        other error could hide a newer image under the name."""
        try:
            found = self._call("image", "inspect", "--format", "{{.Id}}", ref)
            if found.returncode == 0:
                return True
            absent = bool(_NO_SUCH_IMAGE.match(found.stderr.strip()))
            return absent and self._call("image", "tag", image_id, ref).returncode == 0
        except ImageLookupError:
            return False
