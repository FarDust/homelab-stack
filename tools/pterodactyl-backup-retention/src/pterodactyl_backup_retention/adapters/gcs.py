"""GCS adapter over the gcloud CLI (existing node credentials); no shell, arguments only."""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from datetime import datetime
from pathlib import PurePosixPath

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from pterodactyl_backup_retention.domain import RetentionError, StoredObject

SUFFIX = ".tar.gz"


class _Object(BaseModel):
    """One listed version. SDK 413 prints the API names (first choice), later releases print standardized names."""

    model_config = ConfigDict(extra="ignore")
    name: str
    size: int
    crc32c: str = Field(min_length=1, validation_alias=AliasChoices("crc32c", "crc32c_hash"))
    generation: str = Field(min_length=1)
    created: datetime = Field(validation_alias=AliasChoices("timeCreated", "creation_time"))
    # Present only on a version that was deleted or replaced.
    deleted: datetime | None = Field(default=None, validation_alias=AliasChoices("timeDeleted", "noncurrent_time"))

    def stored(self) -> StoredObject:
        uuid = PurePosixPath(self.name).name.removesuffix(SUFFIX)
        return StoredObject(uuid, self.size, self.crc32c, self.created, self.generation, live=self.deleted is None)


_OBJECTS = TypeAdapter(list[_Object])
COMMAND_TIMEOUT_S = 15 * 60  # well under the unit's TimeoutStartSec, so a hung copy still reports a failure
Run = Callable[[list[str]], "subprocess.CompletedProcess[str]"]


def _subprocess_run(command: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, capture_output=True, text=True, check=False, timeout=COMMAND_TIMEOUT_S)


class GcloudStore:
    def __init__(
        self, bucket: str, server_uuid: str, archive_prefix: str, gcloud: str = "gcloud", run: Run = _subprocess_run
    ) -> None:
        self._source = f"gs://{bucket}/{server_uuid}"
        self._archive = f"gs://{bucket}/{archive_prefix.strip('/')}/{server_uuid}"
        self._gcloud = gcloud
        self._run = run

    def _storage(self, action: str, *args: str) -> str:
        try:
            result = self._run([self._gcloud, "storage", *args])
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RetentionError(f"{action} failed: {type(exc).__name__}") from exc
        if result.returncode != 0:
            raise RetentionError(f"{action} failed: {result.stderr.strip()[-200:]}")
        return result.stdout

    def _list(self, pattern: str) -> list[StoredObject]:
        output = self._storage(f"listing {pattern}", "objects", "list", pattern, "--format=json")
        try:
            return [o.stored() for o in _OBJECTS.validate_json(output)]
        except ValidationError as exc:
            raise RetentionError(f"listing {pattern} returned an unexpected document") from exc

    def list_source(self) -> list[StoredObject]:
        return self._list(f"{self._source}/*{SUFFIX}")

    def list_archive(self) -> list[StoredObject]:
        return [o for o in self._list(f"{self._archive}/*{SUFFIX}") if o.live]

    def archive(self, item: StoredObject) -> StoredObject:
        target = f"{self._archive}/{item.uuid}{SUFFIX}"
        source = f"{self._source}/{item.uuid}{SUFFIX}#{item.generation}"
        self._storage(f"archive copy of {item.uuid}", "cp", "--no-clobber", source, target)
        copies = [o for o in self._list(target) if o.live]
        if len(copies) != 1:
            raise RetentionError(f"archive copy of {item.uuid} is not readable after the copy")
        return copies[0]
