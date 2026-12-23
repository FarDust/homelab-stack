from pathlib import Path

import pytest
from docker.errors import DockerException
from prometheus_client.parser import text_string_to_metric_families

from swarm_replica_probe.adapters.docker_engine import DockerEngine, DockerSnapshotError
from swarm_replica_probe.adapters.textfile import TextfilePublisher
from swarm_replica_probe.application.probe import run_once


class FixtureEngine:
    fail_nodes = False
    malformed_service = False
    timeout_nodes = False

    def services(self) -> object:
        return [
            {
                "ID": "api",
                "Spec": {
                    "Name": "api",
                    "Mode": {} if self.malformed_service else {"Replicated": {"Replicas": 1}},
                },
            },
            {"ID": "job", "Spec": {"Name": "job", "Mode": {"GlobalJob": {}}}},
            {"ID": "batch", "Spec": {"Name": "batch", "Mode": {"ReplicatedJob": {}}}},
            {"ID": "global", "Spec": {"Name": "global", "Mode": {"Global": {}}}},
        ]

    def tasks(self, *, filters: dict[str, str]) -> object:
        assert filters == {"desired-state": "running"}
        return [
            {
                "ServiceID": "api",
                "Slot": 1,
                "NodeID": node,
                "Status": {"State": actual},
                "DesiredState": desired,
            }
            for node, actual, desired in [
                ("down", "running", "running"),
                ("ready", "pending", "running"),
                ("ready", "running", "shutdown"),
            ]
        ]

    def nodes(self) -> object:
        if self.fail_nodes:
            raise DockerException("private details")
        if self.timeout_nodes:
            raise TimeoutError("private details")
        return [{"ID": node, "Status": {"State": node}} for node in ("ready", "down")]


def test_snapshot_reports_deficit_and_excludes_job_and_global(tmp_path: Path) -> None:
    path = tmp_path / "replicas.prom"
    run_once(DockerEngine(FixtureEngine()), TextfilePublisher(path), lambda: 120.0)
    actual = {
        family.name: {sample.labels.get("service_name"): sample.value for sample in family.samples}
        for family in text_string_to_metric_families(path.read_text(encoding="utf-8"))
    }
    assert actual["swarm_replica_tasks_desired"] == {"api": 1}
    assert actual["swarm_replica_tasks_running"] == {"api": 0}
    assert actual["swarm_replica_snapshot_timestamp_seconds"] == {None: 120.0}


@pytest.mark.parametrize(
    ("invalid_flag", "diagnostic"),
    [
        ("malformed_service", "services output is missing or invalid"),
        ("fail_nodes", "Docker nodes read failed"),
        ("timeout_nodes", r"Docker nodes read failed \(TimeoutError\)"),
    ],
)
def test_failed_read_preserves_previous_sample(tmp_path: Path, invalid_flag: str, diagnostic: str) -> None:
    path = tmp_path / "replicas.prom"
    engine = FixtureEngine()
    run_once(DockerEngine(engine), TextfilePublisher(path), lambda: 120.0)
    accepted = path.read_bytes()
    setattr(engine, invalid_flag, True)
    with pytest.raises(DockerSnapshotError, match=diagnostic):
        run_once(DockerEngine(engine), TextfilePublisher(path), lambda: 180.0)
    assert path.read_bytes() == accepted
