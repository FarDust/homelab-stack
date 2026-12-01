"""Provenance of a CI job dir: Git work and dependency lock files that let its content be rebuilt.

Decision record: docs/adr/node_disk_retention_adr.md, section "Source custody for CI job dirs".
Read-only, no git command and no link followed. Dependency and build directories are not searched: a lock file or a
repository inside `node_modules` or a virtualenv belongs to a dependency and proves nothing about the job's own
source. A walk failure raises `SourceCustodyUnknownError`; the caller then keeps the dir.
"""

from __future__ import annotations

import os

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
DEPENDENCY_DIRS = frozenset(
    {
        "node_modules",
        ".venv",
        "venv",
        "site-packages",
        ".gradle",
        ".pub-cache",
        ".cargo",
        "target",
        ".tox",
        "__pypackages__",
    }
)


class WalkTreeProvenance:
    def inspect(self, path: str) -> TreeProvenance:
        def fail(exc: OSError) -> None:
            raise SourceCustodyUnknownError(f"cannot walk {exc.filename!a}: {exc.strerror}") from exc

        repository = lockfile = False
        for dirpath, dirnames, filenames in os.walk(path, onerror=fail, followlinks=False):
            if ".git" in dirnames or ".git" in filenames or _is_bare(dirpath, dirnames, filenames):
                repository = True
            lockfile = lockfile or any(name in LOCKFILES for name in filenames)
            if repository and lockfile:
                break
            dirnames[:] = [d for d in dirnames if d != ".git" and d not in DEPENDENCY_DIRS]
        return TreeProvenance(has_repository=repository, has_lockfile=lockfile)


def _is_bare(dirpath: str, dirnames: list[str], filenames: list[str]) -> bool:
    return "HEAD" in filenames and "objects" in dirnames and "refs" in dirnames
