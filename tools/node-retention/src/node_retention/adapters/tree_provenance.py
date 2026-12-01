"""Provenance of a CI job dir: Git work and dependency lock files that let its content be rebuilt.

Decision record: docs/adr/node_disk_retention_adr.md, section "Source custody for CI job dirs".
Read-only, no git command and no link followed. Dependency and build directories are not searched: a lock file or a
repository inside `node_modules` or a virtualenv belongs to a dependency and proves nothing about the job's own
source. A walk failure raises `SourceCustodyUnknownError`; the caller then keeps the dir.
"""

from __future__ import annotations

import os
import stat
from collections.abc import Callable
from typing import NamedTuple

from node_retention.domain.errors import SourceCustodyUnknownError
from node_retention.domain.models import TreeProvenance

LOCKFILES = frozenset(
    {
        "package-lock.json",
        "npm-shrinkwrap.json",
        "yarn.lock",
        "pnpm-lock.yaml",
        "bun.lock",
        "bun.lockb",
        "uv.lock",
        "poetry.lock",
        "pdm.lock",
        "Pipfile.lock",
        "Cargo.lock",
        "pubspec.lock",
        "go.sum",
        "Gemfile.lock",
        "composer.lock",
        "gradle.lockfile",
        "packages.lock.json",
    }
)
# A lock file counts only beside the manifest it locks, so a lone or vendored file proves nothing.
MANIFESTS = frozenset(
    {"package.json", "pyproject.toml", "Pipfile", "Cargo.toml", "go.mod", "pubspec.yaml", "Gemfile", "composer.json",
     "build.gradle", "build.gradle.kts", "requirements.txt", "setup.py"}
)  # fmt: skip
DEPENDENCY_DIRS = frozenset(
    {"node_modules", ".venv", "venv", "site-packages", ".gradle", ".pub-cache", ".cargo", "target", ".tox", ".nox",
     "__pypackages__", "vendor", "pkg", ".cache", "bower_components", ".yarn", ".pnpm-store", ".dart_tool", "Pods",
     ".bundle", ".m2", ".npm", ".terraform", ".stack-work", "dist-newstyle"}
)  # fmt: skip


class _Found(NamedTuple):
    repository: bool
    lockfile: bool
    top_level: bool


class WalkTreeProvenance:
    def inspect(self, path: str) -> TreeProvenance:
        def fail(exc: OSError) -> None:
            raise SourceCustodyUnknownError(f"cannot walk {exc.filename!a}: {exc.strerror}") from exc

        found = self._walk(path, fail)
        if found.top_level or not (found.repository or found.lockfile):
            return TreeProvenance(has_repository=found.repository, has_lockfile=found.lockfile)
        # Custody only below the top level: `path` groups checkouts. Each one must bear custody on its own.
        unproven = []
        try:
            with os.scandir(path) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError as exc:
            raise SourceCustodyUnknownError(f"cannot list {path!a}: {exc.strerror}") from exc
        for entry in entries:
            if entry.name in DEPENDENCY_DIRS or entry.name == ".git" or not _real_dir(entry):
                continue
            sub = self._walk(entry.path, fail)
            if not (sub.repository or sub.lockfile):
                unproven.append(entry.name)
        return TreeProvenance(
            has_repository=found.repository, has_lockfile=found.lockfile, unproven_entries=tuple(unproven)
        )

    @staticmethod
    def _walk(path: str, fail: Callable[[OSError], None]) -> _Found:
        repository = lockfile = top_level = False
        for dirpath, dirnames, filenames in os.walk(path, onerror=fail, followlinks=False):
            here_repo = _has_git(dirpath, dirnames, filenames) or _is_bare(dirpath, dirnames, filenames)
            here_lock = _has_lockfile(dirpath, filenames)
            if dirpath == path and (here_repo or here_lock):
                top_level = True
            repository = repository or here_repo
            lockfile = lockfile or here_lock
            dirnames[:] = [d for d in dirnames if d != ".git" and d not in DEPENDENCY_DIRS]
        return _Found(repository, lockfile, top_level)


def _real_dir(entry: os.DirEntry[str]) -> bool:
    """A directory that is not a link; a link proves nothing and its target is not followed."""
    try:
        return entry.is_dir(follow_symlinks=False)
    except OSError as exc:
        raise SourceCustodyUnknownError(f"cannot stat {entry.path!a}: {exc.strerror}") from exc


def _is_bare(dirpath: str, dirnames: list[str], filenames: list[str]) -> bool:
    return "HEAD" in filenames and "objects" in dirnames and "refs" in dirnames


def _has_git(dirpath: str, dirnames: list[str], filenames: list[str]) -> bool:
    """A real `.git` directory or gitfile; a link named `.git` could point anywhere."""
    if ".git" in dirnames:
        return not os.path.islink(os.path.join(dirpath, ".git"))
    if ".git" in filenames:
        return _regular_file(os.path.join(dirpath, ".git"))
    return False


def _has_lockfile(dirpath: str, filenames: list[str]) -> bool:
    """A non-empty regular lock file beside a project manifest."""
    if not any(name in MANIFESTS for name in filenames):
        return False
    return any(name in LOCKFILES and _regular_file(os.path.join(dirpath, name)) for name in filenames)


def _regular_file(path: str) -> bool:
    try:
        st = os.lstat(path)
    except OSError as exc:
        raise SourceCustodyUnknownError(f"cannot stat {path!a}: {exc.strerror}") from exc
    return stat.S_ISREG(st.st_mode) and st.st_size > 0
