"""Node Exporter textfile metrics (atomic write through prometheus_client)."""

from __future__ import annotations

import time
from datetime import datetime
from pathlib import Path

from prometheus_client import CollectorRegistry, Gauge, write_to_textfile


class TextfileMetrics:
    def __init__(self, path: Path) -> None:
        self._path = path

    def publish(
        self,
        *,
        success: bool,
        newest_completed: datetime | None,
        remote: int,
        local: int,
        archived: int,
        unarchived: int | None,
    ) -> None:
        registry = CollectorRegistry()
        Gauge("pterodactyl_backup_retention_last_run_timestamp_seconds", "Last retention run", registry=registry).set(
            time.time()
        )
        Gauge("pterodactyl_backup_retention_last_run_success", "1 when the last run succeeded", registry=registry).set(
            int(success)
        )
        Gauge("pterodactyl_backup_remote_count", "Complete backups with a GCS object", registry=registry).set(remote)
        Gauge("pterodactyl_backup_local_count", "Complete backups without a GCS object", registry=registry).set(local)
        Gauge("pterodactyl_backup_archived_total_last_run", "Backups archived in the last run", registry=registry).set(
            archived
        )
        if unarchived is not None:
            Gauge(
                "pterodactyl_backup_unarchived_count", "Backups in GCS without an archive copy", registry=registry
            ).set(unarchived)
        if newest_completed is not None:
            Gauge(
                "pterodactyl_backup_newest_completed_timestamp_seconds",
                "Completion time of the newest complete GCS backup",
                registry=registry,
            ).set(newest_completed.timestamp())
        write_to_textfile(str(self._path), registry)
