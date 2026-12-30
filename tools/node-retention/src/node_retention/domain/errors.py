"""Typed failures of the retention policy."""

from __future__ import annotations


class RetentionError(Exception):
    """Base class: the run stops before (or instead of) deleting anything it cannot prove safe."""


class LedgerUnreadableError(RetentionError):
    """The node's job ledger could not be read or parsed, so running jobs are unknown: delete nothing."""


class LedgerRowInvalidError(LedgerUnreadableError):
    """A ledger row parses as JSON but a field the policy reads has the wrong type: running jobs are unknown.

    The message names the row and the field, never the value, which may hold anything an agent wrote.
    """

    def __init__(self, where: str, field: str, problem: str) -> None:
        super().__init__(f"{where}: field {field!r} {problem}")
        self.where = where
        self.field = field


class LedgerWriteError(RetentionError):
    """The ledger did not acknowledge a complete append. A later writer separates any partial record."""


class IncompleteTreeError(RetentionError):
    """A candidate tree could not be completely observed; its age and size are unknown."""


class TreeChangedError(IncompleteTreeError):
    """An entry below the tree vanished while it was read: something is working in the tree, so it is in use."""


class PartialPruneError(IncompleteTreeError):
    """A stale-file prune stopped after recording its completed unlinks."""

    def __init__(self, path: str, freed_bytes: int, removed_path_bytes_hex: list[str], reason: str = "") -> None:
        super().__init__(f"cannot remove stale candidate entry: {path!a}" + (f": {reason}" if reason else ""))
        self.freed_bytes = freed_bytes
        self.removed_path_bytes_hex = tuple(removed_path_bytes_hex)


class EvidenceNotSavedError(RetentionError):
    """The evidence of a tmpfs tree could not be copied to disk, so the tree stays."""


class ProtectedDataListError(RetentionError):
    """The owner's list of protected data is missing or not valid, so no removal may be planned or run."""


class FilesystemTypeUnknownError(RetentionError):
    """The mount table does not say whether a jobs root is memory or a disk, so no rule for job trees can be chosen."""


class TaskLookupError(RetentionError):
    """The state of a Swarm task container is unknown, so it stays."""


class SourceCustodyUnknownError(RetentionError):
    """Whether a tree holds source work kept nowhere else could not be determined: keep the tree."""


class IncompleteProcessScanError(RetentionError):
    """A process reference could not be inspected; consumers are unknown."""


class ProtectedImageError(RetentionError):
    """A protected image is missing or resolves to another id, so no image prune may run."""

    def __init__(self, violations: list[str]) -> None:
        super().__init__("; ".join(violations))
        self.violations = violations


class ImageLookupError(RetentionError):
    """The state of an image could not be determined (daemon error, empty or malformed answer): fail closed."""


class BuildCacheLookupError(RetentionError):
    """Scoped builder-cache usage cannot be determined, so planning fails explicitly."""


class MountScanError(RetentionError):
    """The container mounts could not be read completely (daemon error, or containers kept changing): fail closed."""


class UnsafeRootError(RetentionError, ValueError):
    """A configured root lies outside what the policy may ever prune (system trees, Docker data, `/`)."""
