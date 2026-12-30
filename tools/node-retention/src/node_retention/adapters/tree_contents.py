"""List every file of a tree, and the commit of every repository in it, before the tree is removed."""

from __future__ import annotations

import gzip
import json
import os
from collections.abc import Iterator
from pathlib import Path

from node_retention.adapters.git_custody import GitCustody
from node_retention.domain.errors import EvidenceNotSavedError, SourceCustodyUnknownError
from node_retention.domain.tree_record import TreeContents

_NAME_BYTES = 100


class GzipTreeContents:
    """Writes `<directory>/files-<run>-<tree name>-<inode>.jsonl.gz`, readable by its owner only."""

    def __init__(self, directory: Path, git: GitCustody) -> None:
        self._dir = directory
        self._git = git

    def record(self, tree: str, run_id: str) -> TreeContents:
        """Raises `EvidenceNotSavedError` when any part of the tree cannot be listed; the caller then keeps it."""
        files = size = 0
        target: Path | None = None
        try:
            self._dir.mkdir(parents=True, exist_ok=True)
            # A file name has at most 255 bytes; the inode keeps shortened names apart.
            name = os.fsencode(os.path.basename(tree))[:_NAME_BYTES].decode("utf-8", errors="replace")
            target = self._dir / f"files-{run_id}-{name}-{os.lstat(tree).st_ino}.jsonl.gz"
            fd = os.open(target, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "wb") as raw:
                with gzip.open(raw, "wt", encoding="utf-8") as out:
                    for path in _files(tree):
                        st = os.lstat(path)
                        # `ascii` escapes keep names that are not valid UTF-8.
                        out.write(json.dumps([os.path.relpath(path, tree), st.st_size, int(st.st_mtime)]) + "\n")
                        files, size = files + 1, size + st.st_size
                raw.flush()
                os.fsync(raw.fileno())
            heads = self._git.heads(tree) if os.path.isdir(tree) and not os.path.islink(tree) else []
        except (OSError, SourceCustodyUnknownError) as exc:
            if target is not None:
                target.unlink(missing_ok=True)
            raise EvidenceNotSavedError(f"the contents could not be recorded: {exc}") from exc
        return TreeContents(files_list=str(target), files=files, bytes=size, repositories=heads)

    def discard(self, contents: TreeContents) -> None:
        Path(contents.files_list).unlink(missing_ok=True)


def _files(tree: str) -> Iterator[str]:
    if not os.path.isdir(tree) or os.path.islink(tree):
        yield tree
        return

    def fail(exc: OSError) -> None:
        raise exc

    for folder, folders, names in os.walk(tree, onerror=fail, followlinks=False):
        links = [name for name in folders if os.path.islink(os.path.join(folder, name))]
        yield from (os.path.join(folder, name) for name in (*names, *links))
