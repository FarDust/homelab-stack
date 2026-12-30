"""The ports the planner, its policies and the applier share, with fail-closed defaults."""

from __future__ import annotations

from dataclasses import dataclass, field

from node_retention.application.build_outputs import UnobservedBuildOutputs
from node_retention.domain.errors import EvidenceNotSavedError, SourceCustodyUnknownError
from node_retention.domain.images import ServiceImages
from node_retention.domain.models import TreeProvenance
from node_retention.domain.ports import (
    BuildOutputs,
    Clock,
    Docker,
    EvidenceStore,
    FileSystem,
    IoPressure,
    JobLedger,
    OpenPullRequests,
    Processes,
    ServiceImageFeed,
    SourceCustody,
    TaskContainers,
    TreeContentsStore,
    TreeProvenanceProbe,
)
from node_retention.domain.rules import OpenPrs
from node_retention.domain.tasks import TaskContainer
from node_retention.domain.tree_record import TreeContents


class UnknownPullRequests:
    """Default answer when nothing reports open PRs: unknown, so every PR-tied dir is kept by the step-down."""

    def open_prs(self) -> OpenPrs | None:
        return None


class UnobservedCustody:
    """Default when no custody adapter is wired: custody is unknown, so no tmpfs tree is ever a candidate.

    The production composition root (`cli._ports`) wires `GitCustody`; `tests/test_shm_custody.py` pins that wiring.
    """

    def unpreserved_work(self, path: str) -> str | None:
        raise SourceCustodyUnknownError("no source custody adapter is configured")


class UnsavedEvidence:
    """Default when no evidence store is wired: nothing can be saved, so no whole tmpfs tree is removed."""

    def save(self, tree: str) -> str | None:
        raise EvidenceNotSavedError("no evidence store is configured")


class NoTaskContainers:
    """Default when no adapter is wired: no container is ever a candidate."""

    def containers(self) -> list[TaskContainer]:
        return []

    def writable_bytes(self, container_id: str) -> int:
        return 0

    def protected_file(self, container_id: str) -> str | None:
        return None

    def logs_kept(self, container_id: str) -> bool:
        return False

    def remove(self, container_id: str) -> bool:
        return False


class UnrecordedContents:
    """Default when no store is wired: a tree whose contents cannot be recorded is never removed."""

    def record(self, tree: str, run_id: str) -> TreeContents:
        raise EvidenceNotSavedError("no store for tree contents is configured")

    def discard(self, contents: TreeContents) -> None:
        return None


class UnobservedProvenance:
    """Default when no provenance adapter is wired: unknown, so the step-down never takes a ci-job dir."""

    def inspect(self, path: str) -> TreeProvenance:
        raise SourceCustodyUnknownError("no tree provenance adapter is configured")


class UnknownServiceImages:
    """Default when no feed is configured: unknown, so no tagged image is ever a candidate."""

    def service_images(self) -> ServiceImages | None:
        return None


class UnobservedIoPressure:
    """Default on hosts without `/proc/pressure`: unknown, so tagged images are planned but not removed."""

    def full_avg10(self) -> float | None:
        return None

    def settle(self, seconds: float) -> None:
        return None


@dataclass(frozen=True)
class Ports:
    fs: FileSystem
    procs: Processes
    docker: Docker
    clock: Clock
    jobs: JobLedger
    prs: OpenPullRequests = field(default_factory=UnknownPullRequests)
    custody: SourceCustody = field(default_factory=UnobservedCustody)
    provenance: TreeProvenanceProbe = field(default_factory=UnobservedProvenance)
    outputs: BuildOutputs = field(default_factory=UnobservedBuildOutputs)
    services: ServiceImageFeed = field(default_factory=UnknownServiceImages)
    pressure: IoPressure = field(default_factory=UnobservedIoPressure)
    evidence: EvidenceStore = field(default_factory=UnsavedEvidence)
    tasks: TaskContainers = field(default_factory=NoTaskContainers)
    contents: TreeContentsStore = field(default_factory=UnrecordedContents)
