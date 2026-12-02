"""Own source custody of one ledger-named CI job dir: a Git work tree or a lock file at that dir's own top.

Decision record: docs/adr/node_disk_retention_adr.md, section "Source custody for CI job dirs" (amendment 0.11.3).
Custody is judged at the path itself and never inferred from content below or beside it: a lock file or repository in a
sub-dir is that sub-dir's custody, not its parent's. The path must be a real directory (a link or a file has none). A
lock file counts only beside its manifest, regular and non-empty. Read-only, no git command and no link followed; a
failure to read raises `SourceCustodyUnknownError` and the caller keeps the dir.
"""

from __future__ import annotations

import os
import stat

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


class WalkTreeProvenance:
    def inspect(self, path: str) -> TreeProvenance:
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            return TreeProvenance(has_repository=False, has_lockfile=False)
        except OSError as exc:
            raise SourceCustodyUnknownError(f"cannot stat {path!a}: {exc.strerror}") from exc
        if not stat.S_ISDIR(st.st_mode):
            return TreeProvenance(has_repository=False, has_lockfile=False)
        try:
            with os.scandir(path) as it:
                entries = list(it)
        except OSError as exc:
            raise SourceCustodyUnknownError(f"cannot list {path!a}: {exc.strerror}") from exc
        dirnames = [e.name for e in entries if _real_dir(e)]
        filenames = [e.name for e in entries if e.name not in dirnames]
        return TreeProvenance(
            has_repository=_has_git(path, dirnames, filenames) or _is_bare(path, dirnames, filenames),
            has_lockfile=_has_lockfile(path, filenames),
        )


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
        return True  # `dirnames` holds real directories only, never links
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
