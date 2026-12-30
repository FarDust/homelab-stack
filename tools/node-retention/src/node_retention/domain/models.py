"""Pure data types of the retention policy. No I/O lives in the domain package."""

from __future__ import annotations

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from node_retention.domain.cache_marker import CacheMarker
from node_retention.domain.protection import ProtectedItem
from node_retention.domain.tree_record import TreeRecord


class Category(StrEnum):
    EVIDENCE = "ci-evidence"
    TARBALL = "ci-tarball"
    TOOL_CACHE = "tool-cache"
    STALE_CACHE_FILES = "tool-cache-stale-files"
    CI_SCRATCH = "ci-scratch"
    TMP = "tmp-leftover"
    SHM = "shm-job"
    PYTEST_SCRATCH = "pytest-scratch"
    CI_JOB = "ci-job-ended"
    BUILD_OUTPUT = "build-output"
    DOCKER_IMAGES = "docker-dangling-images"
    DOCKER_UNUSED_IMAGES = "docker-unused-images"
    DOCKER_BUILD_CACHE = "docker-build-cache"
    DOCKER_STOPPED_TASKS = "docker-stopped-tasks"


# Actions whose bytes live on the filesystem of Docker's data root.
DOCKER_ACTIONS = ("docker_image_prune", "docker_image_remove", "docker_builder_prune", "docker_container_remove")


class TreeStats(BaseModel):
    """Size and recency of a path: newest file mtime and atime (directories, symlinks and Git metadata count by
    mtime only)."""

    model_config = ConfigDict(frozen=True)

    size_bytes: int = Field(ge=0)
    newest_mtime: float
    newest_atime: float
    newest_ctime: float = 0.0  # newest change of any entry, the root and directories included
    # A Unix socket is a live IPC endpoint (tmux, ssh-agent, language servers): its holder is not visible as an
    # open path in /proc/<pid>/fd, so a tree that contains one is treated as in use.
    has_socket: bool = False
    # Model weights, a model folder, a game world or a save found in the tree: it stays, whatever the settings say.
    protected: ProtectedItem | None = None

    @property
    def newest_ts(self) -> float:
        """Latest time the content was written or read."""
        return max(self.newest_mtime, self.newest_atime)


class StaleFiles(BaseModel):
    """Regular, singly linked files under a path that were neither read nor written since a cutoff."""

    model_config = ConfigDict(frozen=True)

    size_bytes: int = Field(ge=0)
    count: int = Field(ge=0)


class DanglingImage(BaseModel):
    """An exact, untagged image observed by Docker during planning."""

    model_config = ConfigDict(frozen=True)

    image_id: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    size_bytes: int = Field(ge=0, strict=True)
    # When this node stored it; None = cannot be read, which keeps it.
    placed_at: float | None = None


class Candidate(BaseModel):
    """One deletion the policy proposes. `action` says how it is carried out."""

    model_config = ConfigDict(frozen=True)

    category: Category
    action: Literal[
        "remove_path",
        "prune_stale_files",
        "prune_build_output",
        "docker_image_prune",
        "docker_image_remove",
        "docker_builder_prune",
        "docker_container_remove",
    ]
    path: str
    size_bytes: int = Field(ge=0)
    age_seconds: float = Field(ge=0)
    min_idle_seconds: float = Field(default=0, ge=0)
    reason: str
    # Newest read or write observed after the plan's own reads (the custody check reads `.git`, which can refresh
    # atimes). When set, apply skips the path only on activity newer than this, not on the idle window.
    activity_baseline_ts: float | None = None
    cache_marker: CacheMarker | None = None
    # Whole tmpfs trees: copy the evidence files to disk first; a failed copy keeps the tree.
    save_evidence: bool = False
    # A released tmpfs tree: a person checked its commits and receipts at this time. A later write keeps it.
    released_ts: float | None = None
    released_commit: str | None = None
    # `prune_build_output` only: the exact paths to remove below `path`, and the artifacts that stay.
    removals: list[str] = Field(default_factory=list)
    kept: list[str] = Field(default_factory=list)
    # Only an exact image from the plan may be removed. Old aggregate manifests have no ID and are read-only.
    image_id: str | None = Field(default=None, pattern=r"^sha256:[0-9a-f]{64}$")
    # `docker_image_remove` only: every tag the image had when planned, and the registry digests to pull it again.
    image_refs: list[str] = Field(default_factory=list)
    image_digests: list[str] = Field(default_factory=list)


class OutputPartition(BaseModel):
    """What one build output directory splits into: removable subtrees and files, and what stays."""

    model_config = ConfigDict(frozen=True)

    removals: list[str]
    kept: list[str]
    removable_bytes: int = Field(ge=0)
    has_repository: bool = False


class ProjectScan(BaseModel):
    """Projects found below a root, and the folders that could not be listed."""

    model_config = ConfigDict(frozen=True)

    projects: list[str]
    unlisted: list[str]


class Skipped(BaseModel):
    model_config = ConfigDict(frozen=True)

    path: str
    size_bytes: int
    reason: str
    # Set when only the owner's list keeps an entry that a rule would otherwise have judged; `node-retention kept` lists them.
    protected: ProtectedItem | None = None
    last_used_ts: float | None = None


class TreeProvenance(BaseModel):
    """What lets a job tree be rebuilt: Git work (outside dependency directories) and dependency lock files."""

    model_config = ConfigDict(frozen=True)

    has_repository: bool
    has_lockfile: bool

    @property
    def reproducible(self) -> bool:
        return self.has_repository or self.has_lockfile


class OwnerNotice(BaseModel):
    """A ci-job candidate that is reported to its owner and never pruned, because nothing proves it reproducible."""

    model_config = ConfigDict(frozen=True)

    path: str
    size_bytes: int = Field(ge=0)
    owner: str
    jobs: list[str]
    reason: str


class Plan(BaseModel):
    host: str
    generated_at: float
    root_free_bytes: int
    root_floor_bytes: int
    budget_bytes: int
    budget_used_bytes: int
    # Root guard observes only root-side cache use; scheduled maintenance measures and enforces the global budget.
    root_only: bool = False
    floor_violated: bool
    # Bytes the candidates free on the floor's own filesystem (`st_dev` of `root_mount`); tmpfs, `/tmp` on
    # another volume and Docker's data root do not count toward the floor.
    root_reclaimable_bytes: int = 0
    # Smallest age gate (days) the floor step-down used, None when it was not needed.
    floor_step_days: float | None = None
    # Why the floor stays violated after this plan, empty when the plan reaches it.
    floor_unmet_reason: str = ""
    candidates: list[Candidate]
    skipped: list[Skipped]
    # Ledger-ended CI job dirs the step-down kept because they hold no Git work and no lock file; their owners
    # must act (docs/adr/node_disk_retention_adr.md, "Source custody for CI job dirs").
    owner_notices: list[OwnerNotice] = []
    protected_image_violations: list[str] = []

    @property
    def total_bytes(self) -> int:
        return sum(c.size_bytes for c in self.candidates)


class Outcome(StrEnum):
    DELETED = "deleted"
    SKIPPED_OPEN = "skipped-open-by-process"
    SKIPPED_MOUNTED = "skipped-mounted-by-container"
    SKIPPED_RECENT = "skipped-recently-used"
    SKIPPED_MISSING = "skipped-missing"
    SKIPPED_RUNNING_JOB = "skipped-running-job"
    SKIPPED_UNSAFE = "skipped-unsafe-path"
    SKIPPED_PROTECTED = "skipped-protected-data"
    SKIPPED_IO_PRESSURE = "skipped-io-pressure"
    SKIPPED_UNPRESERVED_SOURCE = "skipped-unpreserved-source"
    SKIPPED_UNREPRODUCIBLE_SOURCE = "skipped-unreproducible-source"
    FAILED = "failed"


class ManifestEntry(BaseModel):
    candidate: Candidate
    outcome: Outcome | None = None
    freed_bytes: int = 0
    removed_path_bytes_hex: list[str] = Field(default_factory=list)
    # Per-image deletion reports no attributable reclaimed-byte total. Record the observed shared filesystem change.
    observed_filesystem_delta_bytes: int | None = None
    # A unique local temporary reference is declared before mutation; a stopped run can leave it as safe custody.
    image_removal_ref: str | None = None
    # Files, commits and owners of the tree, on disk before it is removed.
    record: TreeRecord | None = None
    detail: str = ""


class Manifest(BaseModel):
    host: str
    run_id: str
    started_at: float
    finished_at: float | None = None
    root_free_before: int
    root_only: bool = False
    root_free_after: int | None = None
    entries: list[ManifestEntry]
    owner_notices: list[OwnerNotice] = []
    protected_image_violations: list[str] = []

    @property
    def freed_bytes(self) -> int:
        return sum(e.freed_bytes for e in self.entries)
