"""Stopped copies of Swarm tasks; docs/adr/node_disk_retention_adr.md, "Stopped Swarm task copies (0.23.0)"."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

CONTAINER_ID_PATTERN = r"^[0-9a-f]{64}$"


class TaskContainer(BaseModel):
    """One container that Swarm created for a task on this node."""

    model_config = ConfigDict(frozen=True)

    container_id: str = Field(pattern=CONTAINER_ID_PATTERN)
    name: str = Field(min_length=1)
    service_id: str = Field(min_length=1)
    task_id: str = Field(min_length=1)
    status: str
    health: str | None = None  # None: the container has no health check
    exit_code: int = 0
    created_at: float
    started_at: float | None = None
    finished_at: float | None = None

    @property
    def slot(self) -> str:
        """`<service>.<slot>` (a replica number, or the node id of a global service)."""
        return self.name.removesuffix(f".{self.task_id}")

    @property
    def stopped(self) -> bool:
        return self.status in ("exited", "dead")

    def replaces(self, old: TaskContainer, now: float, steady_s: float) -> bool:
        """True when this container took over the slot of `old` and has run steadily for `steady_s`."""
        return (
            self.service_id == old.service_id
            and self.slot == old.slot
            and self.created_at > old.created_at
            and self.status == "running"
            and self.health in (None, "healthy")
            and self.started_at is not None
            and now - self.started_at >= steady_s
        )
