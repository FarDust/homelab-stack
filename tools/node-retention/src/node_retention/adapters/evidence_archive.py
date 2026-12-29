"""Copy the small evidence files of a tmpfs tree to disk before the tree goes.

Decision record: docs/adr/node_disk_retention_adr.md, section "Finished jobs, bounded reads and evidence (0.22.0)".
"""

from __future__ import annotations

import os
import stat
import tarfile
from fnmatch import fnmatch
from pathlib import Path

from node_retention.domain.errors import EvidenceNotSavedError


class TarEvidenceArchive:
    """Writes `<directory>/<tree name>-<inode>-<change time>.tar.gz`, readable by its owner only, and reads it back."""

    def __init__(self, directory: Path, globs: list[str], subdirs: list[str], max_bytes: int) -> None:
        self._dir = directory
        self._globs = globs
        self._subdirs = subdirs
        self._max = max_bytes

    def save(self, tree: str) -> str | None:
        """Path of the archive, or None when the tree holds no evidence file. Raises when it cannot be proven saved."""
        partial: Path | None = None
        try:
            found = self._files(tree)
            if not found:
                return None
            total = sum(size for _, size in found)
            if total > self._max:
                raise EvidenceNotSavedError(f"evidence of {total >> 20} MiB is over the limit of {self._max >> 20} MiB")
            self._dir.mkdir(parents=True, exist_ok=True)
            root = os.lstat(tree)
            target = self._dir / f"{os.path.basename(tree)}-{root.st_ino}-{int(root.st_ctime)}.tar.gz"
            partial = target.with_name(f".{target.name}.{os.getpid()}")
            fd = os.open(partial, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "wb") as raw:
                with tarfile.open(fileobj=raw, mode="w:gz", dereference=True) as tar:  # hard links as content
                    for name, _ in found:
                        tar.add(os.path.join(tree, name), arcname=name, recursive=False)
                raw.flush()
                os.fsync(raw.fileno())
            with tarfile.open(partial, "r:gz") as tar:
                saved = {member.name: member.size for member in tar}
            if saved != dict(found):
                raise EvidenceNotSavedError("the archive does not hold every evidence file at its size")
            os.replace(partial, target)
            return str(target)
        except (OSError, tarfile.TarError) as exc:
            raise EvidenceNotSavedError(f"{type(exc).__name__} while saving evidence") from exc
        finally:
            if partial is not None:
                partial.unlink(missing_ok=True)

    def _files(self, tree: str) -> list[tuple[str, int]]:
        """(relative name, size) of the matching regular files at the top and, one level down, in the evidence folders."""
        found: list[tuple[str, int]] = []
        for folder in ("", *self._subdirs):
            base = os.path.join(tree, folder) if folder else tree
            if folder and (os.path.islink(base) or not os.path.isdir(base)):
                continue
            with os.scandir(base) as entries:
                for entry in entries:
                    info = entry.stat(follow_symlinks=False)
                    if stat.S_ISREG(info.st_mode) and any(fnmatch(entry.name, glob) for glob in self._globs):
                        found.append((f"{folder}/{entry.name}" if folder else entry.name, info.st_size))
        return sorted(found)
