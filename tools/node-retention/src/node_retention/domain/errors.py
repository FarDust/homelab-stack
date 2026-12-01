"""Typed failures of the retention policy."""

from __future__ import annotations


class RetentionError(Exception):
    """Base class: the run stops before (or instead of) deleting anything it cannot prove safe."""


class LedgerUnreadableError(RetentionError):
    """The node's job ledger could not be read or parsed, so running jobs are unknown: delete nothing."""


class IncompleteTreeError(RetentionError):
    """A candidate tree could not be completely observed; its age and size are unknown."""


class IncompleteProcessScanError(RetentionError):
    """A process reference could not be inspected; consumers are unknown."""


class ProtectedImageError(RetentionError):
    """A protected image is missing or resolves to another id, so no image prune may run."""

    def __init__(self, violations: list[str]) -> None:
        super().__init__("; ".join(violations))
        self.violations = violations


class ImageLookupError(RetentionError):
    """The state of an image could not be determined (daemon error, empty or malformed answer): fail closed."""


class UnsafeRootError(RetentionError, ValueError):
    """A configured root lies outside what the policy may ever prune (system trees, Docker data, `/`)."""
