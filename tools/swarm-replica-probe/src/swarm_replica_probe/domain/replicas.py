"""Count observed slots independently of the Docker and metrics adapters."""

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum


class NodeState(StrEnum):
    READY = "ready"
    DOWN = "down"
    UNKNOWN = "unknown"
    DISCONNECTED = "disconnected"


@dataclass(frozen=True)
class Service:
    id: str
    name: str
    desired: int


@dataclass(frozen=True)
class RunningTask:
    service_id: str
    slot: int | None
    node_id: str | None


@dataclass(frozen=True)
class ReplicaCount:
    service: Service
    running: int | None


def count_replicas(
    services: Sequence[Service],
    tasks: Sequence[RunningTask],
    nodes: Mapping[str, NodeState],
) -> list[ReplicaCount]:
    active_services = {service.id for service in services if service.desired > 0}
    ready: dict[str, set[int]] = defaultdict(set)
    uncertain: dict[str, set[int]] = defaultdict(set)
    invalid_services: set[str] = set()

    for task in tasks:
        if task.service_id not in active_services:
            continue
        if task.slot is None or task.node_id is None:
            invalid_services.add(task.service_id)
            continue
        state = nodes.get(task.node_id)
        if state is NodeState.READY:
            ready[task.service_id].add(task.slot)
        elif state is None or state is NodeState.UNKNOWN:
            uncertain[task.service_id].add(task.slot)

    counts = []
    for service in services:
        slots = ready[service.id]
        incomplete = service.id in invalid_services or bool(uncertain[service.id] - slots)
        counts.append(ReplicaCount(service, None if incomplete else len(slots)))
    return counts
