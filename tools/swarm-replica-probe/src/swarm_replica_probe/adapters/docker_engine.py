"""Decode only the Docker Engine fields used for a replica snapshot."""

from typing import Annotated, Protocol

from docker.errors import DockerException
from pydantic import BaseModel, Field, StrictInt, StringConstraints, TypeAdapter, ValidationError, model_validator

from swarm_replica_probe.domain.replicas import NodeState, RunningTask, Service

NonEmpty = Annotated[str, StringConstraints(strict=True, min_length=1)]
NonNegative = Annotated[StrictInt, Field(ge=0)]
Positive = Annotated[StrictInt, Field(gt=0)]


class DockerSnapshotError(RuntimeError):
    """A Docker list could not be read or did not match its response contract."""


class DockerLists(Protocol):
    def services(self) -> object: ...
    def tasks(self, *, filters: dict[str, str]) -> object: ...
    def nodes(self) -> object: ...


class _Replicated(BaseModel):
    replicas: NonNegative = Field(alias="Replicas")


class _Mode(BaseModel):
    replicated: _Replicated | None = Field(default=None, alias="Replicated")
    global_service: dict[str, object] | None = Field(default=None, alias="Global")
    replicated_job: dict[str, object] | None = Field(default=None, alias="ReplicatedJob")
    global_job: dict[str, object] | None = Field(default=None, alias="GlobalJob")

    @model_validator(mode="after")
    def require_single_mode(self) -> "_Mode":
        modes = (self.replicated, self.global_service, self.replicated_job, self.global_job)
        if sum(mode is not None for mode in modes) != 1:
            raise ValueError("expected one recognized Swarm service mode")
        return self


class _ServiceSpec(BaseModel):
    name: NonEmpty = Field(alias="Name")
    mode: _Mode = Field(alias="Mode")


class _Service(BaseModel):
    id: NonEmpty = Field(alias="ID")
    spec: _ServiceSpec = Field(alias="Spec")


class _TaskStatus(BaseModel):
    state: NonEmpty = Field(alias="State")


class _Task(BaseModel):
    service_id: NonEmpty = Field(alias="ServiceID")
    desired_state: NonEmpty = Field(alias="DesiredState")
    status: _TaskStatus = Field(alias="Status")
    slot: Positive | None = Field(default=None, alias="Slot")
    node_id: NonEmpty | None = Field(default=None, alias="NodeID")


class _NodeStatus(BaseModel):
    state: NodeState = Field(alias="State")


class _Node(BaseModel):
    id: NonEmpty = Field(alias="ID")
    status: _NodeStatus = Field(alias="Status")


_services = TypeAdapter(list[_Service])
_tasks = TypeAdapter(list[_Task])
_nodes = TypeAdapter(list[_Node])


class DockerEngine:
    def __init__(self, client: DockerLists) -> None:
        self._client = client

    def read(self) -> tuple[list[Service], list[RunningTask], dict[str, NodeState]]:
        operation = "services"
        try:
            service_records = _services.validate_python(self._client.services())
            operation = "tasks"
            task_records = _tasks.validate_python(self._client.tasks(filters={"desired-state": "running"}))
            operation = "nodes"
            node_records = _nodes.validate_python(self._client.nodes())
        except (DockerException, OSError) as exc:
            raise DockerSnapshotError(f"Docker {operation} read failed ({type(exc).__name__})") from exc
        except ValidationError as exc:
            fields = ", ".join(".".join(map(str, item["loc"])) for item in exc.errors(include_input=False)[:4])
            raise DockerSnapshotError(f"Docker {operation} output is missing or invalid at {fields}") from exc

        services = [
            Service(item.id, item.spec.name, item.spec.mode.replicated.replicas)
            for item in service_records
            if item.spec.mode.replicated is not None
        ]
        tasks = [
            RunningTask(item.service_id, item.slot, item.node_id)
            for item in task_records
            if item.desired_state == "running" and item.status.state == "running"
        ]
        nodes = {item.id: item.status.state for item in node_records}
        if len(nodes) != len(node_records) or len({item.id for item in services}) != len(services):
            raise DockerSnapshotError("Docker reported duplicate node or service IDs")
        if not nodes:
            raise DockerSnapshotError("Docker returned an empty Swarm node inventory")
        return services, tasks, nodes
