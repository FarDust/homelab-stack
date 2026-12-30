"""Contract for the Loki sync memory correction; see the corresponding ADR."""

from pathlib import Path

import yaml

ROOT = Path(__file__).parents[1]
STACK = ROOT / "stacks/main/logging.yml"


def _sync() -> dict:
    return yaml.safe_load(STACK.read_text(encoding="utf-8"))["services"]["loki-sync"]


def test_budget_allows_concurrent_metadata_without_changing_cpu() -> None:
    resources = _sync()["deploy"]["resources"]
    assert resources["limits"] == {"cpus": "0.5", "memory": "1G"}
    assert resources["reservations"] == {"cpus": "0.05", "memory": "512M"}


def test_the_replica_server_has_room_for_the_whole_file_list() -> None:
    """Measured peak at 112,000 files: 391 MB. The Go target stays under the limit, or the kernel stops the server first."""
    replica = yaml.safe_load(STACK.read_text(encoding="utf-8"))["services"]["loki-replica"]
    assert replica["deploy"]["resources"]["limits"] == {"cpus": "0.25", "memory": "512M"}
    assert replica["environment"]["GOMEMLIMIT"] == "320MiB"


def test_backup_and_replica_contract_remains_intact() -> None:
    service = _sync()
    environment = service["environment"]
    assert (
        environment["LOKI_SYNC_SCHEDULE_GCS"]
        == "${LOKI_SYNC_SCHEDULE_GCS:-7,37 * * * *}"
    )
    assert (
        environment["LOKI_SYNC_SCHEDULE_REPLICA"]
        == "${LOKI_SYNC_SCHEDULE_REPLICA:-*/5 * * * *}"
    )
    assert (
        environment["LOKI_SYNC_SCHEDULE_GCS_FULL"]
        == "${LOKI_SYNC_SCHEDULE_GCS_FULL:-45 3 * * *}"
    )
    assert (
        environment["LOKI_SYNC_SCHEDULE_REPLICA_FULL"]
        == "${LOKI_SYNC_SCHEDULE_REPLICA_FULL:-15 3 * * *}"
    )
    assert (
        environment["LOKI_SYNC_SCHEDULE_PRUNE"]
        == "${LOKI_SYNC_SCHEDULE_PRUNE:-30 4 * * *}"
    )
    assert (
        environment["LOKI_SYNC_SCHEDULE_CHECK"]
        == "${LOKI_SYNC_SCHEDULE_CHECK:-0 5 * * *}"
    )
    source_mount = next(
        mount
        for mount in service["volumes"]
        if isinstance(mount, dict) and mount["target"] == "/source"
    )
    assert source_mount["target"] == "/source"
    assert source_mount["read_only"] is True
    assert source_mount["bind"]["create_host_path"] is False
    assert service["image"] == "rclone/rclone:1.75.2"


def test_update_preserves_sync_single_instance_and_rollback() -> None:
    deployment = _sync()["deploy"]
    assert deployment["mode"] == "replicated"
    assert deployment["replicas"] == 1
    assert deployment["update_config"] == {
        "order": "stop-first",
        "failure_action": "rollback",
    }
    assert deployment["placement"]["constraints"] == [
        "node.labels.swarm.leader != true",
        "node.labels.storage.manager == true",
    ]
