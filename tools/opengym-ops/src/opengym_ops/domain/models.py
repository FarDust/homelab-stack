"""What the cluster and the keeper report, as typed values."""

from dataclasses import dataclass, field

from pydantic import BaseModel


class Snapshot(BaseModel):
    id: str
    unix: int
    epoch: int
    users: int
    fingerprint: str
    verified: bool
    is_final: bool


class Report(BaseModel):
    """`opengym-keeper report`."""

    snapshots: int
    newest_verified: Snapshot | None
    newest_final: Snapshot | None


class Restored(BaseModel):
    """`opengym-keeper restore`."""

    restored: Snapshot
    epoch: int
    milliseconds: int


@dataclass(frozen=True, slots=True)
class Node:
    name: str
    ready: bool
    active: bool
    labels: dict[str, str]

    @property
    def usable(self) -> bool:
        return self.ready and self.active and self.labels.get("node.ephemeral") != "true"


@dataclass(frozen=True, slots=True)
class Task:
    id: str
    node: str
    state: str
    exit_code: int | None
    # A node that is down keeps the last state of its tasks; only this tells that Swarm replaced them.
    wanted: bool = True


@dataclass(frozen=True, slots=True)
class SecretFile:
    """A Swarm secret and the file it is made from."""

    name: str
    target: str
    file: str


@dataclass(frozen=True, slots=True)
class ApiSpec:
    """The API service as the stack file defines it with the current variables."""

    image: str
    web_image: str
    environment: dict[str, str]
    secrets: tuple[SecretFile, ...]
    volume: str
    tier: str

    @property
    def epoch(self) -> int:
        return int(self.environment["KEEPER_EPOCH"])


@dataclass(frozen=True, slots=True)
class Job:
    """A container that runs once in the cluster and is removed after its output is read."""

    name: str
    image: str
    args: tuple[str, ...]
    constraints: tuple[str, ...]
    networks: tuple[str, ...]
    environment: dict[str, str] = field(default_factory=dict)
    secrets: tuple[tuple[str, str], ...] = ()
    volume: str | None = None
    entrypoint: str | None = None
    user: str | None = None
