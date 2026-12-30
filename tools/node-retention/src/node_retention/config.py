"""Typed thresholds and paths. Environment prefix NODE_RETENTION_, nested delimiter `__`."""

from __future__ import annotations

import posixpath
from functools import cached_property
from pathlib import Path

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from node_retention.domain.errors import UnsafeRootError
from node_retention.domain.protection import ProtectedData
from node_retention.domain.release import TmpfsRelease
from node_retention.domain.rules import IMAGE_ID, is_within
from node_retention.protected_data_file import ProtectedDataList, read_protected_data

GIB = 1024**3

# System trees and Docker/Pterodactyl data are never pruned, whatever the configuration says. `/dev/shm`
# job scratch is the one allowed path under `/dev`.
FORBIDDEN_ROOTS = (
    "/bin", "/boot", "/etc", "/lib", "/lib64", "/proc", "/sbin", "/sys", "/usr", "/var/lib", "/srv/docker", "/run",
)



class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="NODE_RETENTION_", extra="forbid")

    host: str = Field(min_length=1)
    home: Path = Field(default_factory=Path.home)
    ci_root: Path
    tmp_root: Path = Path("/tmp")
    shm_jobs_root: Path = Path("/dev/shm/agent-jobs")
    state_dir: Path
    ledger_path: Path
    textfile_dir: Path = Path("/var/lib/node_exporter/textfile_collector")
    textfile_helper_image: str = "busybox:1.37"

    root_mount: Path = Path("/")
    root_free_floor_gib: float = 8.0
    cache_budget_gib: float = 6.0

    idle_hours: float = 24.0
    evidence_days: float = 14.0
    tarball_days: float = 7.0
    tmp_idle_days: float = 7.0
    # `/dev/shm/agent-jobs` is RAM: every tree is judged by four rules (docs/adr/node_disk_retention_adr.md,
    # section "Tmpfs job trees"). Owner lira; review 2026-11-26.
    # 1. any tree untouched for this long goes, whatever its lane does (unless a process uses it).
    shm_idle_hours: float = 24.0
    # 2. a tree untouched for this long goes when its lane has no running job in the ledger (deferred rows do not count).
    shm_idle_minutes: float = 120.0
    # 3. when the whole directory exceeds this size the oldest idle trees go first until it fits (memory only).
    shm_cap_gib: float = 8.0
    # Trees touched more recently than this survive even a cap eviction.
    shm_cap_min_idle_minutes: float = 10.0
    # A jobs root on a disk instead of memory: none of the rules above applies. A tree goes only when that disk has less
    # than this free, the ledger shows its job over, and nothing used it for this long ("Job trees on a disk (0.25.0)").
    job_disk_free_floor_gib: float = Field(default=50.0, ge=0)
    job_disk_idle_days: float = Field(default=7.0, ge=1)
    # The owner's list of data that stays, one file per node for every cleaner (docs/adr/protected_data_list_adr.md).
    protected_data_file: Path = Path("/etc/homelab/protected-data.json")
    # A malformed ledger row older than this is skipped (it cannot describe a running job); a recent or
    # undated one still fails closed. A single legacy row once disabled all retention for five days.
    ledger_malformed_tolerance_hours: float = 48.0
    # Job dirs whose pid is dead: a dead owner is stronger evidence than the 24 h idle window.
    shm_dead_idle_hours: float = 1.0
    # Direct children of tmpfs outside the job trees: nothing else collects them, so they stay in RAM and swap
    # (docs/adr/node_disk_retention_adr.md, "Stray tmpfs entries"). Directories only; an empty value disables the rule.
    shm_stray_root: Path | None = Path("/dev/shm")
    shm_stray_hours: float = Field(default=48.0, ge=25.0)
    # A read protects a tree for this long only, once its last write is older than the window that applies to it: a scan
    # that reads every file would otherwise keep the tree for ever. At least 25 h where the mount records only the first
    # read of a day (`relatime`), because a recent read is not visible there
    # ("Reads and forged times (0.21.0)").
    shm_read_protect_hours: float = Field(default=12.0, ge=1)
    # Copied to `<ci_root>/tmpfs-evidence` before a whole tmpfs tree goes, and kept there for `evidence_days`: files at
    # the top of the tree that match, and all files of these folders. Over the limit, or when the copy fails, the tree stays.
    shm_evidence_globs: list[str] = [
        "*.json", "*.jsonl", "*.log", "*.xml", "*.out", "*.err", "*.stderr", "*.stdout", "*.exit", "*.txt", "*.csv",
        "*evidence*.tar", "*evidence*.tar.gz",
    ]
    shm_evidence_folders: list[str] = ["receipts", "evidence", "logs"]
    shm_evidence_max_mib: int = Field(default=64, ge=1)
    # Job trees a person asked to keep for now; put the owner and the review date beside it in the private settings.
    shm_job_keep_names: list[str] = []
    # Finished trees a person released, with an end date ("Released tmpfs trees (0.24.0)").
    shm_release: TmpfsRelease | None = None
    shm_stray_keep_names: list[str] = ["agent-jobs", "lt-*", "sem.*"]
    # Regenerable subtrees inside a tmpfs tree that source custody keeps (a bare repository, unpushed refs): swap-backed
    # pages of venvs and test scratch are the bulk of what such trees hold, and `uv sync` or the next run rebuilds them.
    # Directory names or globs; an empty list disables the rule (docs/adr/node_disk_retention_adr.md, "Regenerable
    # subtrees and finished-lane directories"). Add runner-specific scratch names through the environment.
    shm_regenerable_names: list[str] = [
        ".venv",
        "node_modules",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "pytest-of-*",
    ]
    shm_regenerable_depth: int = Field(default=6, ge=1, le=10)
    shm_regenerable_min_mib: int = Field(default=16, ge=1)
    # A guard run that found nothing to free on the floor's filesystem is not repeated for this long, unless free
    # space drops further ("Guard back-off").
    guard_futile_backoff_hours: float = Field(default=6.0, ge=0)
    guard_futile_drop_mib: int = Field(default=512, ge=0)
    # Stopped copies of Swarm tasks go when a newer copy of the slot runs steadily and the log store (the Loki service
    # named here, on this node) holds their last line. Without a name the rule is off.
    stopped_task_log_service: str | None = None
    # Services (globs of the container name) whose stopped copies stay, because they keep data outside a volume.
    stopped_task_keep: list[str] = []
    stopped_task_hours: float = Field(default=1.0, ge=0.25)
    stopped_task_steady_minutes: float = Field(default=10.0, ge=1)
    docker_build_cache_days: int = 7

    # Unused tagged images (docs/adr/node_disk_retention_adr.md, "Unused tagged images (0.21.0)"). The shorter ages
    # apply while Docker's filesystem is at least this full; the run then stops when host I/O is saturated.
    docker_pressure_percent: float = Field(default=85.0, gt=0, le=100)
    docker_build_cache_pressure_days: int = Field(default=1, ge=1)
    # An untagged image goes this long after the node stored it: a rebuild leaves the last build of a running lane untagged.
    image_untagged_hours: float = Field(default=24.0, ge=1)
    image_unused_enabled: bool = True
    image_unused_days: float = Field(default=14.0, ge=1)
    image_unused_pressure_days: float = Field(default=3.0, ge=1)
    image_max_io_full_percent: float = Field(default=30.0, gt=0, le=100)
    image_pause_seconds: float = Field(default=5.0, ge=0)
    # JSON written by tools/open-prs-feed from the Swarm manager; missing or older than the limit means unknown, and
    # every tagged image then stays.
    service_images_file: Path | None = None
    service_images_max_age_hours: float = Field(default=2.0, gt=0)

    # Fixed-size volumes that hold pytest owned scratch (`HEADLESS_PYTEST_SCRATCH_ROOT`, for example an LV mounted at
    # `/ps`). Direct children named `run-<pid>-<random>` whose pid is dead go after `pytest_scratch_dead_hours`;
    # while the root holds more than `pytest_scratch_cap_gib`, dead ones idle for `pytest_scratch_cap_min_idle_minutes`
    # go oldest first. Children with any other name are never candidates (docs/adr/node_disk_retention_adr.md,
    # "Pytest scratch volumes").
    pytest_scratch_roots: list[Path] = []
    pytest_scratch_dead_hours: float = 2.0
    pytest_scratch_cap_gib: float = 4.0
    pytest_scratch_cap_min_idle_minutes: float = 15.0

    # Names under ci_root that are removed when older than evidence_days.
    evidence_globs: list[str] = ["dashboard-*", "*-evidence", "*.bundle", "er-release-*"]
    # Names under home that are git-archive tarballs of CI runs.
    tarball_globs: list[str] = ["pr[0-9]*-*.tar"]
    # Direct children of these directories are individually prunable tool caches.
    cache_roots: list[Path] = []
    # Single directories that are tool caches.
    cache_units: list[Path] = []
    # Caches whose files are independent (content-addressed): pruned file by file, never as a whole.
    stale_file_units: list[Path] = []
    # Directories whose children are CI job scratch (logs, build contexts, archives).
    ci_scratch_roots: list[Path] = []
    ci_scratch_days: float = 14.0
    # Directories whose direct child directories are CI job dirs (checkouts, run scratch, evidence) that the job
    # ledger names. While `/` is under its floor these are judged by ledger `end` rows with stepped age gates.
    ci_job_roots: list[Path] = []
    # Names under the job roots that are tooling or stores, never job dirs (node toolchain, port claims, shims,
    # the durable evidence store).
    ci_job_keep_names: list[str] = ["tools", "slots", "bin", "evidence", "jra"]
    # Root floor step-down (docs/adr/node_disk_retention_adr.md, "Root floor on its own device"; owner lira,
    # review 2026-12-09): while `/` is under its floor after the normal rules, ledger-ended CI job dirs on `/`
    # become candidates at these ages (days), largest first, oldest dirs first, until the floor is met.
    floor_step_days: list[float] = [3.0, 1.0]
    # Reproducible Dart/Flutter build output (`build`, `.dart_tool` beside `pubspec.lock`) in job dirs without Git
    # (docs/adr/node_disk_retention_adr.md, "Build output in non-git job dirs"). A project is taken when nothing in it
    # was written for `build_output_idle_hours` and at least `build_output_min_mib` is removable. APK/AAB stay.
    build_output_enabled: bool = True
    build_output_idle_hours: float = Field(default=48.0, ge=24.0)
    build_output_min_mib: int = Field(default=32, ge=1)
    build_output_depth: int = Field(default=5, ge=1, le=8)
    # JSON list of open PR numbers (`[201, 382]`) written by whatever has GitHub access; absent or older than
    # `open_prs_max_age_hours` means unknown, and every dir tied to any PR number is then kept.
    open_prs_file: Path | None = None
    # Repository of each open PR and the repositories the feed covers (`open-prs.detail.json` of tools/open-prs-feed).
    # Unset: `<open_prs_file stem>.detail.json` beside it. Missing or stale: a PR number protects in any repository.
    open_prs_detail_file: Path | None = None
    open_prs_max_age_hours: float = 2.0
    # Images that must never be pruned, as reference -> expected image id (`sha256:...`). Empty by default: the
    # real mapping comes from the node's private settings (JSON in NODE_RETENTION_PROTECTED_IMAGE_REFS).
    protected_image_refs: dict[str, str] = {}
    # Never touched, whatever their age (matched against the full path).
    protected_globs: list[str] = [
        "*/journey-rollback*",
        "*/jt-dumps*",
        "*/ledger.jsonl*",
        "*/pterodactyl",
        "*/pterodactyl/*",
        "*/olympus*",
        "*/queue-archives*",
    ]

    @field_validator("shm_release", mode="before")
    @classmethod
    def _blank_release_is_none(cls, value: object) -> object:
        return None if value == "" else value

    @field_validator("shm_stray_root", mode="before")
    @classmethod
    def _empty_disables_strays(cls, value: object) -> object:
        return None if value == "" else value

    @field_validator("shm_regenerable_names")
    @classmethod
    def _regenerable_names_are_specific(cls, names: list[str]) -> list[str]:
        """A name is one directory name or glob: never a path, `.git`, or a pattern that matches everything."""
        for name in names:
            if not name.strip("*?") or "/" in name or name == ".git":
                raise ValueError(f"shm_regenerable_names holds {name!r}: use specific directory names or globs")
        return names

    @model_validator(mode="after")
    def _pytest_scratch_is_bounded(self) -> Settings:
        """A zero idle gate would delete a run that just failed; a non-positive cap would delete every dead run."""
        if (
            self.pytest_scratch_dead_hours < 0.25
            or self.pytest_scratch_cap_min_idle_minutes < 5
            or self.pytest_scratch_cap_gib <= 0
        ):
            raise ValueError(
                "pytest_scratch_dead_hours must be at least 0.25, pytest_scratch_cap_min_idle_minutes at least 5 and "
                "pytest_scratch_cap_gib positive"
            )
        return self

    @model_validator(mode="after")
    def _floor_steps_are_positive(self) -> Settings:
        if any(d <= 0 for d in self.floor_step_days):
            raise ValueError(f"floor_step_days must be positive, got {self.floor_step_days}")
        return self

    @model_validator(mode="after")
    def _protected_images_are_well_formed(self) -> Settings:
        """An expected id is a full `sha256:<64 hex>` id, so an empty or short value can never match an answer."""
        for ref, expected in self.protected_image_refs.items():
            if not ref.strip():
                raise ValueError("protected_image_refs holds an empty reference")
            if not IMAGE_ID.match(expected):
                raise ValueError(f"protected image {ref!r}: expected id must match sha256:<64 hex>, got {expected!r}")
        return self

    @model_validator(mode="after")
    def _deletion_roots_are_safe(self) -> Settings:
        """Every root the policy deletes under is absolute, normalized and outside the forbidden trees."""
        for root in self.deletion_roots():
            text = root.as_posix()
            if not text.startswith("/") or posixpath.normpath(text) != text or text == "/":
                raise UnsafeRootError(f"retention root {text!r} must be an absolute, normalized path other than /")
            if text.startswith("/dev/") and not is_within(text, "/dev/shm"):
                raise UnsafeRootError(f"retention root {text!r} lies under /dev outside /dev/shm")
            for forbidden in FORBIDDEN_ROOTS:
                if is_within(text, forbidden):
                    raise UnsafeRootError(f"retention root {text!r} lies under the forbidden tree {forbidden}")
        return self

    @cached_property
    def protected_data_list(self) -> ProtectedDataList:
        """Raises `ProtectedDataListError` when the list cannot be used."""
        return read_protected_data(self.protected_data_file)

    @property
    def protected_data(self) -> ProtectedData:
        return self.protected_data_list.data

    def deletion_roots(self) -> list[Path]:
        """Directories whose children may be removed, plus the cache units that may be pruned themselves."""
        return [
            self.home,
            self.ci_root,
            self.ci_root / "jra",
            self.tmp_root,
            self.shm_jobs_root,
            *([self.shm_stray_root] if self.shm_stray_root else []),
            *self.pytest_scratch_roots,
            *self.cache_roots,
            *self.ci_scratch_roots,
            *self.ci_job_roots,
            *self.cache_units,
            *self.stale_file_units,
        ]

    def is_allowed_target(self, path: str) -> bool:
        """True when `path` is a cache unit or lies strictly below one of the deletion roots."""
        units = {u.as_posix() for u in (*self.cache_units, *self.stale_file_units)}
        if path in units:
            return True
        parents = (self.home, self.ci_root, self.ci_root / "jra", self.tmp_root, self.shm_jobs_root)
        roots = [
            r.as_posix()
            for r in (
                *parents,
                *([self.shm_stray_root] if self.shm_stray_root else []),
                *self.pytest_scratch_roots,
                *self.cache_roots,
                *self.ci_scratch_roots,
                *self.ci_job_roots,
            )
        ]
        return any(is_within(path, r) and path != r for r in roots)

    @property
    def open_prs_detail_path(self) -> Path | None:
        if self.open_prs_detail_file is not None or self.open_prs_file is None:
            return self.open_prs_detail_file
        return self.open_prs_file.with_name(f"{self.open_prs_file.stem}.detail.json")

    @property
    def shm_evidence_dir(self) -> Path:
        return self.ci_root / "tmpfs-evidence"

    @property
    def shm_cap_bytes(self) -> int:
        return int(self.shm_cap_gib * GIB)

    @property
    def floor_bytes(self) -> int:
        return int(self.root_free_floor_gib * GIB)

    @property
    def budget_bytes(self) -> int:
        return int(self.cache_budget_gib * GIB)
