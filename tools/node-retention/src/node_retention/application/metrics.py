"""Prometheus textfile rendering for the node_exporter textfile collector.

The guard rewrites the check file every 10 minutes; prune results live in their own file so that a guard run
never erases the result of the last prune (and with it the `NodeRetentionRunFailed` alert). The tmpfs collection
(`shm-gc`) runs far more often than `apply`, so it has a file and a `scope="shm"` label of its own: its success says
nothing about the last prune of `/`. Decision record: docs/adr/node_disk_retention_adr.md, "One result per kind of run".
"""

from __future__ import annotations

from node_retention.config import Settings

CHECK_FILE = "node_retention.prom"
RUN_FILE = "node_retention_run.prom"
SHM_RUN_FILE = "node_retention_shm_run.prom"
SHM_SCOPE = "shm"


def render_metrics(settings: Settings, *, free_bytes: int, now: float, images_ok: bool) -> str:
    """Free space, floor, the protected image check and the time of the last check (guard or apply).

    `images_ok` is the `verify-images` result. The maintenance stack reads it from this file before its own prunes
    (stacks/main/configs/maintenance/image-retention.sh), so it is written on every node that runs the guard.
    """
    host = settings.host
    lines = [
        "# HELP node_retention_root_free_bytes Free bytes on the monitored root filesystem.",
        "# TYPE node_retention_root_free_bytes gauge",
        f'node_retention_root_free_bytes{{host="{host}"}} {free_bytes}',
        "# HELP node_retention_root_floor_bytes Policy floor for free bytes on the root filesystem.",
        "# TYPE node_retention_root_floor_bytes gauge",
        f'node_retention_root_floor_bytes{{host="{host}"}} {settings.floor_bytes}',
        "# HELP node_retention_protected_images_ok 1 when every protected image is present with its expected id.",
        "# TYPE node_retention_protected_images_ok gauge",
        f'node_retention_protected_images_ok{{host="{host}"}} {int(images_ok)}',
        "# HELP node_retention_last_check_timestamp_seconds Unix time of the last guard or apply check.",
        "# TYPE node_retention_last_check_timestamp_seconds gauge",
        f'node_retention_last_check_timestamp_seconds{{host="{host}"}} {int(now)}',
    ]
    return "\n".join(lines) + "\n"


def render_run_metrics(
    settings: Settings,
    *,
    now: float,
    freed_bytes: int,
    success: bool,
    planned_bytes: int,
    owner_notice_bytes: int | None = None,
    owner_notice_paths: int | None = None,
    scope: str | None = None,
) -> str:
    """Result of the last prune run, including one that failed before deleting anything.

    `scope` names a kind of run other than `apply`, whose series keep their labels.
    """
    labels = f'host="{settings.host}"' + (f',scope="{scope}"' if scope is not None else "")
    lines = [
        "# HELP node_retention_last_run_timestamp_seconds Unix time of the last prune run.",
        "# TYPE node_retention_last_run_timestamp_seconds gauge",
        f'node_retention_last_run_timestamp_seconds{{{labels}}} {int(now)}',
        "# HELP node_retention_last_run_success 1 when the last prune run had no failed entry and did not abort.",
        "# TYPE node_retention_last_run_success gauge",
        f'node_retention_last_run_success{{{labels}}} {int(success)}',
        "# HELP node_retention_last_run_freed_bytes Bytes freed by the last prune run.",
        "# TYPE node_retention_last_run_freed_bytes gauge",
        f'node_retention_last_run_freed_bytes{{{labels}}} {freed_bytes}',
        "# HELP node_retention_last_planned_bytes Bytes the last plan proposed to free.",
        "# TYPE node_retention_last_planned_bytes gauge",
        f'node_retention_last_planned_bytes{{{labels}}} {planned_bytes}',
    ]
    if owner_notice_paths is not None and owner_notice_bytes is not None:
        # A failed run publishes no notice gauges: it observed nothing, so it must not report zero.
        lines += [
            "# HELP node_retention_owner_notice_paths CI job dirs seen by the last step-down with no Git work and no lock file.",
            "# TYPE node_retention_owner_notice_paths gauge",
            f'node_retention_owner_notice_paths{{{labels}}} {owner_notice_paths}',
            "# HELP node_retention_owner_notice_bytes Bytes in the dirs counted by node_retention_owner_notice_paths.",
            "# TYPE node_retention_owner_notice_bytes gauge",
            f'node_retention_owner_notice_bytes{{{labels}}} {owner_notice_bytes}',
        ]
    return "\n".join(lines) + "\n"
