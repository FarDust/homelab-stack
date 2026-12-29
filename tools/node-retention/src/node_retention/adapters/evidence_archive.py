"""Copy the small evidence files of a tmpfs tree to disk before the tree goes.

Decision record: docs/adr/node_disk_retention_adr.md, section "Finished jobs, bounded reads and evidence (0.22.0)".
"""

from __future__ import annotations

import hashlib
import os
import stat
import tarfile
from fnmatch import fnmatch
from pathlib import Path
from typing import IO

from node_retention.domain.errors import EvidenceNotSavedError


class TarEvidenceArchive:
    """Writes `<directory>/<tree name>-<inode>-<n>.tar.gz`, readable by its owner only, and reads it back.

    Evidence is every file of the evidence folders, at any depth, and the files at the top of the tree that match a glob.
    An earlier archive is never replaced: a second attempt on a half-removed tree would hold less than the first. An
    attempt that finds the same evidence again reuses the archive it already wrote.
    """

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
            total = sum(os.stat(os.path.join(tree, name)).st_size for name in found)
            if total > self._max:
                raise EvidenceNotSavedError(f"evidence of {total >> 20} MiB is over the limit of {self._max >> 20} MiB")
            self._dir.mkdir(parents=True, exist_ok=True)
            stem = f"{os.path.basename(tree)}-{os.lstat(tree).st_ino}"
            partial = self._dir / f".{stem}.{os.getpid()}"
            fd = os.open(partial, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "wb") as raw:
                with tarfile.open(fileobj=raw, mode="w:gz", dereference=True) as tar:  # hard links as content
                    for name in found:
                        tar.add(os.path.join(tree, name), arcname=name, recursive=False)
                raw.flush()
                os.fsync(raw.fileno())
            digests = {name: _file_sha256(os.path.join(tree, name)) for name in found}
            if _digests(partial) != digests:
                raise EvidenceNotSavedError("the archive differs from the evidence files")
            return str(self._publish(partial, stem, digests))
        except (OSError, EOFError, tarfile.TarError) as exc:
            raise EvidenceNotSavedError(f"{type(exc).__name__} while saving evidence") from exc
        finally:
            if partial is not None:
                partial.unlink(missing_ok=True)

    def _publish(self, partial: Path, stem: str, digests: dict[str, str]) -> Path:
        """Link the finished file to the first free name; `os.link` fails on an existing one."""
        number = 1
        while True:
            target = self._dir / f"{stem}-{number}.tar.gz"
            try:
                os.link(partial, target)
                break
            except FileExistsError:
                if _same(target, digests):
                    return target
                number += 1
        if hasattr(os, "O_DIRECTORY"):
            fd = os.open(self._dir, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        return target

    def _files(self, tree: str) -> list[str]:
        """Relative names of the evidence files. Raises on anything in an evidence folder that a copy would lose."""
        found: list[str] = []
        with os.scandir(tree) as entries:
            for entry in entries:
                if entry.name in self._subdirs and entry.is_dir(follow_symlinks=False):
                    found.extend(self._below(tree, entry.name))
                elif entry.is_symlink():
                    wanted = entry.name in self._subdirs or self._matches(entry.name)
                    found.extend(self._link(tree, entry.name) if wanted else [])
                elif entry.is_file(follow_symlinks=False) and self._matches(entry.name):
                    found.append(entry.name)
        return sorted(found)

    def _matches(self, name: str) -> bool:
        return any(fnmatch(name, glob) for glob in self._globs)

    def _below(self, tree: str, folder: str) -> list[str]:
        found: list[str] = []
        with os.scandir(os.path.join(tree, folder)) as entries:
            for entry in entries:
                name = f"{folder}/{entry.name}"
                mode = entry.stat(follow_symlinks=False).st_mode
                if stat.S_ISDIR(mode):
                    found.extend(self._below(tree, name))
                elif stat.S_ISREG(mode):
                    found.append(name)
                elif stat.S_ISLNK(mode):
                    found.extend(self._link(tree, name))
                else:
                    raise EvidenceNotSavedError(f"{name} is neither a file nor a folder")
        return found

    def _link(self, tree: str, name: str) -> list[str]:
        """A link to a file of the tree is copied as that file. One that leads out of the tree, or nowhere, loses nothing
        when the tree goes. One to a folder that is not copied anyway keeps the tree."""
        root = os.path.realpath(tree)
        target = os.path.realpath(os.path.join(tree, name))
        if not target.startswith(root + os.sep) or not os.path.exists(target):
            return []
        if os.path.isfile(target):
            return [name]
        if os.path.relpath(target, root).split(os.sep)[0] in self._subdirs:
            return []
        raise EvidenceNotSavedError(f"{name} links to a folder that is not copied")


def _digests(archive: Path) -> dict[str, str]:
    with tarfile.open(archive, "r:gz") as tar:
        contents = ((member.name, tar.extractfile(member)) for member in tar)
        return {name: _sha256(content) for name, content in contents if content is not None}


def _same(archive: Path, digests: dict[str, str]) -> bool:
    try:
        return _digests(archive) == digests
    except (OSError, EOFError, tarfile.TarError):
        return False


def _file_sha256(path: str) -> str:
    with open(path, "rb") as stream:
        return _sha256(stream)


def _sha256(stream: IO[bytes]) -> str:
    return hashlib.file_digest(stream, "sha256").hexdigest()
