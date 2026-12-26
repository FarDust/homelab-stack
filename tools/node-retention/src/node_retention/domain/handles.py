"""Read-only reference evidence; a negative observation is scoped, not deletion authority."""

from __future__ import annotations

from pathlib import Path, PurePosixPath
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class Evidence(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class FileIdentity(Evidence):
    major: int = Field(ge=0)
    minor: int = Field(ge=0)
    inode: int = Field(gt=0)


class MountRecord(Evidence):
    mount_id: int = Field(gt=0)
    parent_id: int = Field(ge=0)
    major: int = Field(ge=0)
    minor: int = Field(ge=0)
    root: PurePosixPath
    point: PurePosixPath
    filesystem: str = Field(min_length=1)
    options: tuple[str, ...]


class TargetRoot(Evidence):
    major: int = Field(ge=0)
    minor: int = Field(ge=0)
    root: PurePosixPath
    view: PurePosixPath


class TargetSnapshot(Evidence):
    target: Path
    identities: tuple[FileIdentity, ...] = Field(min_length=1)
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    roots: tuple[TargetRoot, ...] = Field(min_length=1)
    entries: int = Field(gt=0)


class ThreadIdentity(Evidence):
    pid: int = Field(gt=0)
    tid: int = Field(gt=0)
    start_ticks: int = Field(ge=0)
    proc_inode: int = Field(gt=0)
    mount_namespace: str | None
    linkless: bool
    root_identity: FileIdentity | None
    root_mount_id: int | None = Field(gt=0)


class MountView(Evidence):
    namespace: str
    root_identity: FileIdentity
    root_mount_id: int = Field(gt=0)

    @property
    def key(self) -> tuple[str, int, int, int, int]:
        return (self.namespace, self.root_identity.major, self.root_identity.minor,
                self.root_identity.inode, self.root_mount_id)


class HandleReference(Evidence):
    kind: str = Field(min_length=1)
    pid: int = Field(gt=0)
    tid: int = Field(gt=0)
    location: str = Field(min_length=1)
    identity: FileIdentity | None = None


class ProcessScan(Evidence):
    pid_namespace_before: str
    pid_namespace_after: str | None
    before: tuple[ThreadIdentity, ...]
    after: tuple[ThreadIdentity, ...]
    mount_namespaces: tuple[str, ...]
    mount_views: tuple[MountView, ...]
    references: tuple[HandleReference, ...]
    issues: tuple[str, ...]


class NamespaceObservation(Evidence):
    scope: Literal["procfs-visible-processes-and-per-root-mountinfo"] = "procfs-visible-processes-and-per-root-mountinfo"
    target: Path
    expected_pid_namespace: str | None
    observed_pid_namespace: str | None
    processes: int = Field(ge=0)
    threads: int = Field(ge=0)
    mount_namespaces: tuple[str, ...]
    required_mount_views: tuple[MountView, ...]
    observed_mount_views: tuple[MountView, ...]
    target_fingerprint_before: str | None
    target_fingerprint_after: str | None
    target_stable: bool
    census_stable: bool
    references: tuple[HandleReference, ...]
    issues: tuple[str, ...]

    @property
    def complete(self) -> bool:
        return (
            self.expected_pid_namespace is not None
            and self.observed_pid_namespace == self.expected_pid_namespace
            and self.processes > 0
            and self.threads >= self.processes
            and bool(self.mount_namespaces)
            and bool(self.required_mount_views)
            and frozenset(self.required_mount_views) == frozenset(self.observed_mount_views)
            and self.target_fingerprint_before is not None
            and self.target_fingerprint_before == self.target_fingerprint_after
            and self.target_stable
            and self.census_stable
            and not self.issues
        )
