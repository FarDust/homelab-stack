"""Publish a complete snapshot with the maintained atomic textfile writer."""

from collections.abc import Sequence
from pathlib import Path

from prometheus_client import CollectorRegistry, Gauge, write_to_textfile

from swarm_replica_probe.domain.replicas import ReplicaCount


class TextfilePublisher:
    def __init__(self, path: Path) -> None:
        self._path = path

    def publish(self, counts: Sequence[ReplicaCount], observed_at: float) -> None:
        registry = CollectorRegistry()
        desired = Gauge(
            "swarm_replica_tasks_desired",
            "Declared replicas for a Swarm replicated service",
            ["service_id", "service_name"],
            registry=registry,
        )
        running = Gauge(
            "swarm_replica_tasks_running",
            "Desired-running slots observed Running on Ready nodes",
            ["service_id", "service_name"],
            registry=registry,
        )
        freshness = Gauge(
            "swarm_replica_snapshot_timestamp_seconds",
            "Unix time at the start of the last published Swarm replica snapshot",
            registry=registry,
        )

        for item in counts:
            labels = (item.service.id, item.service.name)
            desired.labels(*labels).set(item.service.desired)
            if item.running is not None:
                running.labels(*labels).set(item.running)
        freshness.set(observed_at)
        write_to_textfile(str(self._path), registry)
