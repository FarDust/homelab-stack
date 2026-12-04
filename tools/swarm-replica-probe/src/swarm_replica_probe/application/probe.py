"""Read the current snapshot and publish it only after successful parsing."""

from collections.abc import Callable, Mapping, Sequence
from typing import Protocol

from swarm_replica_probe.domain.replicas import NodeState, ReplicaCount, RunningTask, Service, count_replicas


class SnapshotReader(Protocol):
    def read(self) -> tuple[Sequence[Service], Sequence[RunningTask], Mapping[str, NodeState]]: ...


class SnapshotPublisher(Protocol):
    def publish(self, counts: Sequence[ReplicaCount], observed_at: float) -> None: ...


def run_once(reader: SnapshotReader, publisher: SnapshotPublisher, clock: Callable[[], float]) -> None:
    observed_at = clock()
    services, tasks, nodes = reader.read()
    publisher.publish(count_replicas(services, tasks, nodes), observed_at)
