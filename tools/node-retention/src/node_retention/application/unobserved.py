"""A candidate tree that could not be read completely is kept, and the run goes on with the others.

Decision record: docs/adr/node_disk_retention_adr.md, section "Trees that change while they are read".
"""

from __future__ import annotations

from node_retention.domain.errors import IncompleteTreeError, TreeChangedError
from node_retention.domain.models import Skipped


def unobserved_skip(path: str, exc: IncompleteTreeError) -> Skipped:
    """Why one tree is kept this run.

    An entry that vanished mid-read means something is working in the tree: it is in use. Any other error (EACCES,
    EIO, a missing root) leaves the tree unknown, and an unknown tree is kept: it fails closed for that tree only.
    """
    if isinstance(exc, TreeChangedError):
        return Skipped(path=path, size_bytes=0, reason=f"changed while it was read, in use: {exc}")
    return Skipped(path=path, size_bytes=0, reason=f"unreadable while judged, kept: {exc}")
