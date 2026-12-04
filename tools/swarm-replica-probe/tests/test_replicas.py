from swarm_replica_probe.domain.replicas import NodeState, RunningTask, Service, count_replicas


def test_worker_down_does_not_hide_replica_loss() -> None:
    services = [Service("api", "api", 2), Service("idle", "idle", 0), Service("uncertain", "uncertain", 1)]
    tasks = [
        RunningTask("api", 1, "ready"),
        RunningTask("api", 1, "ready"),
        RunningTask("api", 2, "down"),
        RunningTask("idle", 1, "ready"),
        RunningTask("uncertain", 1, "unknown"),
    ]
    nodes = {"ready": NodeState.READY, "down": NodeState.DOWN, "unknown": NodeState.UNKNOWN}

    assert {result.service.id: result.running for result in count_replicas(services, tasks, nodes)} == {
        "api": 1,
        "idle": 0,
        "uncertain": None,
    }
