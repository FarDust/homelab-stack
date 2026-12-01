"""Provenance of a CI job dir: Git work and dependency lock files that let its content be rebuilt.

Decision record: docs/adr/node_disk_retention_adr.md, section "Source custody for CI job dirs" (amendment 0.11.2).
One recursive rule judges every entry beneath the dir:

- a directory whose own top level holds a Git work tree (a real `.git` dir or gitfile) or a bare repository is covered
  whole; `SourceCustody` checks that work tree separately;
- a directory whose own top level holds a lock file beside its manifest is covered whole, except a path a ledger row
  names below it: that path is another job's checkout and is judged on its own by this same rule, because loose files
  never confer custody to a sibling directory;
- any other directory is a container, covered only when every entry in it is covered by this rule. A loose file, a
  link, or a dependency or build directory at a container's top level holds no custody of its own, so it is unproven,
  and so is every ancestor of it up to the judged dir (fail closed).

Read-only, no git command and no link followed. A lock file or repository inside `node_modules` or a virtualenv belongs
to a dependency and proves nothing. A walk failure or an over-deep chain of containers raises
`SourceCustodyUnknownError`; the caller then keeps the dir.
"""

from __future__ import annotations

import os
import posixpath
import stat
from collections.abc import Collection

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
MAX_CONTAINER_DEPTH = 64  # deeper nesting is not judged: unknown custody, so the dir is kept
MAX_REPORTED = 50


class _Verdict:
    __slots__ = ("lockfile", "repository", "unproven")

    def __init__(self) -> None:
        self.repository = False
        self.lockfile = False
        self.unproven: list[str] = []

    @property
    def custody(self) -> bool:
        return self.repository or self.lockfile

    def merge(self, rel: str, sub: _Verdict) -> None:
        """Fold a sub-dir's verdict in. A sub-dir with no custody anywhere is named itself, not its contents; one
        that holds only empty dirs holds nothing to lose."""
        self.repository = self.repository or sub.repository
        self.lockfile = self.lockfile or sub.lockfile
        if sub.custody:
            self.unproven.extend(sub.unproven)
        elif sub.unproven:
            self.unproven.append(rel)


class WalkTreeProvenance:
    def inspect(self, path: str, job_paths: Collection[str] = ()) -> TreeProvenance:
        """Judge `path` by the recursive rule. `job_paths` are paths ledger rows name; those strictly below `path`
        are checkout boundaries that a lock file above them does not cover."""
        root = posixpath.normpath(path)
        anchors = {posixpath.normpath(j) for j in job_paths}
        found = self._judge(root, root, {a for a in anchors if _below(a, root)}, 0)
        unproven = tuple(found.unproven[:MAX_REPORTED]) if found.custody else ()
        return TreeProvenance(has_repository=found.repository, has_lockfile=found.lockfile, unproven_entries=unproven)

    def _judge(self, root: str, path: str, anchors: set[str], depth: int) -> _Verdict:
        if depth > MAX_CONTAINER_DEPTH:
            raise SourceCustodyUnknownError(f"containers nested deeper than {MAX_CONTAINER_DEPTH} below {root!a}")
        entries = _list(path)
        dirnames = [e.name for e in entries if _real_dir(e)]
        filenames = [e.name for e in entries if e.name not in dirnames]
        verdict = _Verdict()
        if _has_git(path, dirnames, filenames) or _is_bare(path, dirnames, filenames):
            verdict.repository = True
            return verdict
        if _has_lockfile(path, filenames):
            verdict.lockfile = True
            for anchor in _outermost(path, anchors):
                if _reachable_dir(path, anchor):
                    verdict.merge(posixpath.relpath(anchor, root), self._judge(root, anchor, anchors, depth + 1))
            return verdict
        # A container: every entry must be covered on its own.
        for entry in entries:
            sub = posixpath.join(path, entry.name)
            rel = posixpath.relpath(sub, root)
            if entry.name in dirnames and entry.name not in DEPENDENCY_DIRS and entry.name != ".git":
                verdict.merge(rel, self._judge(root, sub, anchors, depth + 1))
            else:
                verdict.unproven.append(rel)  # a loose file, a link, or a dependency dir outside any project
        return verdict


def _below(path: str, base: str) -> bool:
    return path != base and path.startswith(base.rstrip("/") + "/")


def _list(path: str) -> list[os.DirEntry[str]]:
    try:
        with os.scandir(path) as it:
            return sorted(it, key=lambda e: e.name)
    except OSError as exc:
        raise SourceCustodyUnknownError(f"cannot list {path!a}: {exc.strerror}") from exc


def _outermost(path: str, anchors: set[str]) -> list[str]:
    """Anchors strictly below `path` that lie below no other such anchor; deeper ones are judged inside them."""
    out: list[str] = []
    for anchor in sorted(a for a in anchors if _below(a, path)):
        if not any(_below(anchor, o) for o in out):
            out.append(anchor)
    return out


def _reachable_dir(base: str, anchor: str) -> bool:
    """True when `anchor` is a real directory reached from `base` through no link. A missing path, a file, or a path
    through a link is no separate checkout here: a file stays covered and a link is never followed."""
    current = base
    for part in posixpath.relpath(anchor, base).split("/"):
        current = posixpath.join(current, part)
        try:
            st = os.lstat(current)
        except FileNotFoundError:
            return False
        except OSError as exc:
            raise SourceCustodyUnknownError(f"cannot stat {current!a}: {exc.strerror}") from exc
        if not stat.S_ISDIR(st.st_mode):
            return False
    return True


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
