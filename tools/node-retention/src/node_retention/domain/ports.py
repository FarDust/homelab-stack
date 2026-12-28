"""Ports the application layer depends on; adapters implement them."""

from __future__ import annotations

from collections.abc import Callable
from typing import Protocol

from node_retention.domain.models import (
    DanglingImage,
    OutputPartition,
    ProjectScan,
    StaleFiles,
    TreeProvenance,
    TreeStats,
)
from node_retention.domain.rules import OpenPrs


class FileSystem(Protocol):
    def children(self, path: str) -> list[str]: ...
    def stats(self, path: str) -> TreeStats: ...
    def exists(self, path: str) -> bool: ...
    def read_cache_record(self, path: str) -> str | None: ...
    def stale_files(self, path: str, cutoff_ts: float) -> StaleFiles: ...
    def prune_stale_files(self, path: str, cutoff_ts: float, open_paths: Callable[[], set[str]]) -> int: ...
    def remove(self, path: str) -> None: ...

    def times(self, path: str) -> tuple[int, int]:
        """(atime, mtime) in nanoseconds of the entry itself."""
        ...

    def set_times(self, path: str, times: tuple[int, int]) -> None: ...
    def owned_by_current_user(self, path: str) -> bool: ...

    def is_dir(self, path: str) -> bool: ...

    def owned_throughout(self, path: str) -> bool: ...
    def free_bytes(self, path: str) -> int: ...

    def resolve(self, path: str) -> str:
        """Canonical path with every symlink resolved (`os.path.realpath`)."""
        ...

    def mount_points(self) -> set[str]:
        """Every mount point of this mount namespace (`/proc/self/mountinfo`)."""
        ...

    def device(self, path: str) -> int:
        """Device id (`st_dev` of `lstat`) of the filesystem that holds `path`; raises when it does not exist."""
        ...

    def find_dirs(self, path: str, names: list[str], max_depth: int) -> list[str]:
        """Outermost directories below `path` (never `path` itself) whose name matches a glob of `names`, at most
        `max_depth` levels down, sorted.

        A match is not entered, `.git` directories and links are not entered or reported, and a folder that cannot be
        listed is passed over (nothing in it is proposed). A missing `path` has none.
        """
        ...

    def read_record(self, path: str) -> str | None:
        """Text of a small record file (at most 4 KiB) read without updating its atime, or None when absent.

        Reading must not refresh the atime: a tree's newest read is part of its idle time.
        """
        ...


class Processes(Protocol):
    def open_paths(self) -> set[str]:
        """Observed process paths; raise if a reference cannot be inspected due to permissions."""
        ...

    def is_alive(self, pid: int) -> bool: ...


class Docker(Protocol):
    def mount_sources(self) -> set[str]:
        """Host paths bind-mounted into any container (running or stopped)."""
        ...

    def image_id(self, ref: str) -> str | None:
        """Full image id (`sha256:...`) the tag or reference resolves to, or None when no such image exists."""
        ...

    def data_root(self) -> str:
        """Docker's data directory (`DockerRootDir`): images and build cache live on its filesystem."""
        ...

    def remove_dangling_image(self, image_id: str, temporary_ref: str) -> bool:
        """Remove one planned image only if still dangling; return whether deletion was verified."""
        ...

    def remove_path_as_root(self, path: str) -> None: ...
    def prune_build_cache(self, older_than_hours: int) -> int: ...
    def build_cache_reclaimable(self) -> int: ...
    def dangling_images(self) -> list[DanglingImage]: ...


class SourceCustody(Protocol):
    def unpreserved_work(self, path: str) -> str | None:
        """Why `path` holds source work kept nowhere else (uncommitted changes, stashes, commits on no remote), or None.

        Raises `SourceCustodyUnknownError` when that cannot be determined, so the caller keeps the tree.
        """
        ...


class TreeProvenanceProbe(Protocol):
    def inspect(self, path: str) -> TreeProvenance:
        """Whether `path` itself is a real directory with a Git work tree or a lock-paired manifest at its own top.

        Custody below or beside `path` does not count. A missing path, a file or a link has none.

        Raises `SourceCustodyUnknownError` when the tree cannot be walked completely, so the caller keeps it.
        """
        ...


class BuildOutputs(Protocol):
    def projects(self, root: str, depth: int, skip_names: list[str]) -> ProjectScan:
        """Dart or Flutter project directories (manifest plus lock file) with build output, at most `depth` below `root`.

        Links, hidden directories and `skip_names` are not entered. A folder that cannot be listed is reported and
        passed over; raises `IncompleteTreeError` when `root` itself cannot be listed.
        """
        ...

    def partition(self, path: str, protected_globs: list[str]) -> OutputPartition:
        """Split one output directory into what may be removed and what is kept (artifacts and protected paths);
        raises `IncompleteTreeError`."""
        ...


class Ledger(Protocol):
    def append(self, row: dict[str, object]) -> None: ...


class JobLedger(Protocol):
    skipped_lines: list[int]  # malformed rows the last read skipped (old rows only; recent ones raise)

    def rows(self) -> list[dict[str, object]]:
        """Every row of the node's job ledger.

        Raises `LedgerUnreadableError` when the ledger is missing, unreadable or holds a malformed row (including a
        row whose `id`, `pid`, `event`, path or text field has the wrong type: `LedgerRowInvalidError`), so the
        caller deletes nothing (fail closed).
        """
        ...


class OpenPullRequests(Protocol):
    def open_prs(self) -> OpenPrs | None:
        """PRs that are open in the repositories CI runs for, or None when that is unknown.

        Unknown is a valid answer: the node may have no GitHub credentials. Callers then protect every path
        tied to any PR number (fail closed).
        """
        ...


class Publisher(Protocol):
    def publish(self, name: str, text: str) -> None: ...


class Clock(Protocol):
    def now(self) -> float: ...
