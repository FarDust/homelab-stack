"""GCS adapter over the gcloud CLI (existing node credentials); no shell, arguments only."""

from __future__ import annotations

import subprocess

from pterodactyl_backup_retention.domain import RetentionError


class GcloudStore:
    def __init__(self, bucket: str, server_uuid: str, archive_prefix: str, gcloud: str = "gcloud") -> None:
        self._live = f"gs://{bucket}/{server_uuid}"
        self._archive = f"gs://{bucket}/{archive_prefix.strip('/')}/{server_uuid}"
        self._gcloud = gcloud

    def _run(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([self._gcloud, "storage", *args], capture_output=True, text=True, check=False)

    def _size(self, uri: str) -> int | None:
        result = self._run("ls", "--long", uri)
        if result.returncode != 0:
            if "matched no objects" in result.stderr or "One or more URLs matched no objects" in result.stderr:
                return None
            raise RetentionError(f"gcloud storage ls failed for {uri}: {result.stderr.strip()[:200]}")
        first = result.stdout.split()
        return int(first[0]) if first and first[0].isdigit() else None

    def size_of_backup(self, uuid: str) -> int | None:
        return self._size(f"{self._live}/{uuid}.tar.gz")

    def archive_backup(self, uuid: str) -> int:
        result = self._run("cp", f"{self._live}/{uuid}.tar.gz", f"{self._archive}/{uuid}.tar.gz")
        if result.returncode != 0:
            raise RetentionError(f"archive copy failed for {uuid}: {result.stderr.strip()[:200]}")
        size = self._size(f"{self._archive}/{uuid}.tar.gz")
        if size is None:
            raise RetentionError(f"archived object for {uuid} is not readable after copy")
        return size
