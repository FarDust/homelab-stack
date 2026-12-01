"""Source custody of a job tree: does it hold Git work that exists nowhere else?

Decision record: docs/adr/node_disk_retention_adr.md, section "Tmpfs collection apart from the root hold".
Read-only. Any failure to observe raises `SourceCustodyUnknownError`; the caller then keeps the tree.

The trees are untrusted (job checkouts, container output), and their repository configuration can name commands
(`core.fsmonitor`, hooks, filters). Git therefore runs with those commands disabled and, on Linux, through `setpriv`
with every ambient and inheritable capability cleared, so nothing it starts inherits the collector's read
capabilities. `GIT_OPTIONAL_LOCKS=0` keeps `git status` from rewriting the index.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys

from node_retention.domain.errors import SourceCustodyUnknownError

# Dependency and build trees never hold the job's own source; skipping them bounds the walk.
_SKIP_DIRS = frozenset({"node_modules", ".venv", "__pycache__", ".tox", ".mypy_cache", ".pytest_cache"})
_SAFE_CONFIG = (
    "-c", "safe.directory=*",
    "-c", "core.fsmonitor=false",
    "-c", f"core.hooksPath={os.devnull}",
    "-c", "core.untrackedCache=false",
    "-c", "protocol.allow=never",
)  # fmt: skip


def _default_drop_prefix() -> list[str]:
    """Command prefix that clears inherited capabilities; empty where Linux capabilities do not exist."""
    if not sys.platform.startswith("linux"):
        return []
    setpriv = shutil.which("setpriv")
    if setpriv is None:
        raise SourceCustodyUnknownError("setpriv (util-linux) is missing: git would inherit capabilities")
    return [setpriv, "--inh-caps=-all", "--ambient-caps=-all", "--"]


def _is_bare_repository(dirpath: str, dirnames: list[str], filenames: list[str]) -> bool:
    return "HEAD" in filenames and "objects" in dirnames and "refs" in dirnames and os.path.basename(dirpath) != ".git"


class GitCustody:
    def __init__(self, timeout_s: float = 60.0, drop_prefix: list[str] | None = None) -> None:
        self._timeout_s = timeout_s
        self._drop_prefix = drop_prefix

    def unpreserved_work(self, path: str) -> str | None:
        for kind, repo in self._repositories(path):
            if kind == "bare":
                return f"bare Git repository {repo!a}: its refs may be the only copy"
            reason = self._work_tree_reason(repo)
            if reason is not None:
                return reason
        return None

    def _repositories(self, path: str) -> list[tuple[str, str]]:
        def fail(exc: OSError) -> None:
            raise SourceCustodyUnknownError(f"cannot walk {exc.filename!a}: {exc.strerror}") from exc

        found: list[tuple[str, str]] = []
        for dirpath, dirnames, filenames in os.walk(path, onerror=fail, followlinks=False):
            if _is_bare_repository(dirpath, dirnames, filenames):
                found.append(("bare", dirpath))
                dirnames[:] = []
                continue
            if ".git" in dirnames or ".git" in filenames:
                found.append(("work", dirpath))
            # Keep walking inside a work tree: a repository nested under an ignored directory is not visible to the
            # outer `git status`.
            dirnames[:] = [d for d in dirnames if d != ".git" and d not in _SKIP_DIRS]
        return found

    def _git(self, repo: str, *args: str) -> str:
        # Inherited GIT_* variables could point git at another repository; the ceiling stops discovery above `repo`.
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(
            GIT_OPTIONAL_LOCKS="0",
            GIT_CEILING_DIRECTORIES=os.path.dirname(repo),
            GIT_NO_LAZY_FETCH="1",
            GIT_TERMINAL_PROMPT="0",
            LC_ALL="C",
        )
        prefix = _default_drop_prefix() if self._drop_prefix is None else self._drop_prefix
        try:
            proc = subprocess.run(
                [*prefix, "git", *_SAFE_CONFIG, "-C", repo, *args],
                capture_output=True,
                text=True,
                errors="replace",
                timeout=self._timeout_s,
                env=env,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SourceCustodyUnknownError(f"git {args[0]} in {repo!a} failed: {exc}") from exc
        if proc.returncode != 0:
            raise SourceCustodyUnknownError(
                f"git {args[0]} in {repo!a} exited {proc.returncode}: {proc.stderr.strip()[:200]!a}"
            )
        return proc.stdout

    def _work_tree_reason(self, repo: str) -> str | None:
        status = self._git(repo, "status", "--porcelain=v1", "--untracked-files=normal", "--ignore-submodules=none")
        if status.strip():
            return f"Git work tree {repo!a} has uncommitted or untracked changes"
        # Every commit any ref or HEAD reaches (branches, tags, stash, detached HEAD) must also be reachable from a
        # remote-tracking ref; an empty repository has none and passes.
        if self._git(repo, "rev-list", "--max-count=1", "--all", "--not", "--remotes").strip():
            return f"Git work tree {repo!a} has commits, tags or stashes on no remote-tracking branch"
        return None
