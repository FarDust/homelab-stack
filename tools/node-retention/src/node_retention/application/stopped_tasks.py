"""Stopped copies that Swarm left behind after it replaced a task.

Decision record: docs/adr/node_disk_retention_adr.md, section "Stopped Swarm task copies (0.23.0)". A copy goes when it
stopped `stopped_task_hours` ago, a newer container of the same service and slot runs steadily on this node, and its
last log line is found in the log store. Everything else stays and is listed. Containers that Swarm did not create are
never judged here.
"""

from __future__ import annotations

from node_retention.application.planning_types import Ports
from node_retention.config import Settings
from node_retention.domain.models import Candidate, Category, Skipped
from node_retention.domain.rules import name_matches_any
from node_retention.domain.tasks import TaskContainer


def still_replaced(copy: TaskContainer, containers: list[TaskContainer], settings: Settings, now: float) -> str | None:
    """Why the copy must stay, or None when it stopped long enough ago and its slot is served."""
    if not copy.stopped or copy.finished_at is None:
        return "not a stopped container with a known end"
    if name_matches_any(copy.name, settings.stopped_task_keep):
        return "kept by name in the settings"
    if now - copy.finished_at < settings.stopped_task_hours * 3600:
        return f"stopped less than {settings.stopped_task_hours:g} h ago"
    if not any(other.replaces(copy, now, settings.stopped_task_steady_minutes * 60) for other in containers):
        return "no healthy newer copy of its slot runs on this node"
    return None


def stopped_task_candidates(settings: Settings, ports: Ports, now: float) -> tuple[list[Candidate], list[Skipped]]:
    if not settings.stopped_task_log_service:
        return [], []
    chosen: list[Candidate] = []
    kept: list[Skipped] = []
    containers = ports.tasks.containers()
    for copy in containers:
        if not copy.stopped:
            continue
        path = f"docker:container:{copy.container_id}"
        why = still_replaced(copy, containers, settings, now)
        if why is None and not ports.tasks.logs_kept(copy.container_id):
            why = "its last log line was not found in the log store"
        why = why or ports.tasks.protected_file(copy.container_id)
        size = ports.tasks.writable_bytes(copy.container_id)
        if why is not None:
            kept.append(Skipped(path=path, size_bytes=size, reason=f"{copy.name}: {why}"))
            continue
        chosen.append(
            Candidate(
                category=Category.DOCKER_STOPPED_TASKS,
                action="docker_container_remove",
                path=path,
                size_bytes=size,
                age_seconds=max(0.0, now - (copy.finished_at or now)),
                reason=f"stopped copy {copy.name} (exit {copy.exit_code}); Swarm runs a newer one and its logs are stored",
            )
        )
    return chosen, kept
