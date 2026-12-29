"""Prometheus textfile rendering for the node_exporter textfile collector.

The guard rewrites the check file every 10 minutes; prune results live in their own file so that a guard run
never erases the result of the last prune (and with it the `NodeRetentionRunFailed` alert).
"""

from __future__ import annotations

from node_retention.config import Settings

CHECK_FILE = "node_retention.prom"
RUN_FILE = "node_retention_run.prom"
APPLY_FILE = "node_retention_apply.prom"
DOCKER_FILE = "node_retention_docker.prom"
SHM_SUCCESS_FILE = "node_retention_shm_success.prom"
SHM_ATTEMPT_FILE = "node_retention_shm_attempt.prom"


def render_apply_metrics(settings: Settings, *, now: float, docker_used_percent: float) -> str:
    """End of the last full `apply` run, the only one that cleans Docker."""
    host = settings.host
    return (
        "# HELP node_retention_apply_last_run_timestamp_seconds Unix time when the last full prune ended.\n"
        "# TYPE node_retention_apply_last_run_timestamp_seconds gauge\n"
        f'node_retention_apply_last_run_timestamp_seconds{{host="{host}"}} {int(now)}\n'
        "# HELP node_retention_apply_docker_used_percent Used share of Docker's filesystem right after that run.\n"
        "# TYPE node_retention_apply_docker_used_percent gauge\n"
        f'node_retention_apply_docker_used_percent{{host="{host}"}} {docker_used_percent:.2f}\n'
    )


def render_docker_metrics(settings: Settings, *, used_percent: float, feed_ok: bool) -> str:
    """Use of Docker's filesystem and the level at which the shorter image and build cache ages apply."""
    host = settings.host
    return (
        "# HELP node_retention_docker_used_percent Used share of the filesystem that holds Docker's data root.\n"
        "# TYPE node_retention_docker_used_percent gauge\n"
        f'node_retention_docker_used_percent{{host="{host}"}} {used_percent:.2f}\n'
        "# HELP node_retention_docker_pressure_percent Level at which the pressure ages apply.\n"
        "# TYPE node_retention_docker_pressure_percent gauge\n"
        f'node_retention_docker_pressure_percent{{host="{host}"}} {settings.docker_pressure_percent:g}\n'
        "# HELP node_retention_service_feed_ok 1 when the list of service images is fresh; 0 keeps every tagged image.\n"
        "# TYPE node_retention_service_feed_ok gauge\n"
        f'node_retention_service_feed_ok{{host="{host}"}} {int(feed_ok)}\n'
    )


def render_shm_attempt_metrics(settings: Settings, *, now: float, success: bool) -> str:
    """Separate last-attempt result so a recent success cannot hide a new failure."""
    return (
        "# HELP node_retention_shm_last_attempt_timestamp_seconds Unix time of the last tmpfs collection attempt.\n"
        "# TYPE node_retention_shm_last_attempt_timestamp_seconds gauge\n"
        f'node_retention_shm_last_attempt_timestamp_seconds{{host="{settings.host}"}} {int(now)}\n'
        "# HELP node_retention_shm_last_attempt_success 1 when the last tmpfs collection attempt succeeded.\n"
        "# TYPE node_retention_shm_last_attempt_success gauge\n"
        f'node_retention_shm_last_attempt_success{{host="{settings.host}"}} {int(success)}\n'
    )


def render_shm_success_metrics(settings: Settings, *, now: float) -> str:
    """Publish only after successful collection; failed runs preserve the last success."""
    return (
        "# HELP node_retention_shm_last_success_timestamp_seconds Unix time of the last successful tmpfs collection.\n"
        "# TYPE node_retention_shm_last_success_timestamp_seconds gauge\n"
        f'node_retention_shm_last_success_timestamp_seconds{{host="{settings.host}"}} {int(now)}\n'
    )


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
) -> str:
    """Result of the last prune run, including one that failed before deleting anything."""
    host = settings.host
    lines = [
        "# HELP node_retention_last_run_timestamp_seconds Unix time of the last prune run.",
        "# TYPE node_retention_last_run_timestamp_seconds gauge",
        f'node_retention_last_run_timestamp_seconds{{host="{host}"}} {int(now)}',
        "# HELP node_retention_last_run_success 1 when the last prune run had no failed entry and did not abort.",
        "# TYPE node_retention_last_run_success gauge",
        f'node_retention_last_run_success{{host="{host}"}} {int(success)}',
        "# HELP node_retention_last_run_freed_bytes Bytes freed by the last prune run.",
        "# TYPE node_retention_last_run_freed_bytes gauge",
        f'node_retention_last_run_freed_bytes{{host="{host}"}} {freed_bytes}',
        "# HELP node_retention_last_planned_bytes Bytes the last plan proposed to free.",
        "# TYPE node_retention_last_planned_bytes gauge",
        f'node_retention_last_planned_bytes{{host="{host}"}} {planned_bytes}',
    ]
    if owner_notice_paths is not None and owner_notice_bytes is not None:
        # A failed run publishes no notice gauges: it observed nothing, so it must not report zero.
        lines += [
            "# HELP node_retention_owner_notice_paths CI job dirs seen by the last step-down with no Git work and no lock file.",
            "# TYPE node_retention_owner_notice_paths gauge",
            f'node_retention_owner_notice_paths{{host="{host}"}} {owner_notice_paths}',
            "# HELP node_retention_owner_notice_bytes Bytes in the dirs counted by node_retention_owner_notice_paths.",
            "# TYPE node_retention_owner_notice_bytes gauge",
            f'node_retention_owner_notice_bytes{{host="{host}"}} {owner_notice_bytes}',
        ]
    return "\n".join(lines) + "\n"
