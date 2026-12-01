"""Source custody of a job tree: does it hold Git work that exists nowhere else?

Decision record: docs/adr/node_disk_retention_adr.md, section "Tmpfs collection apart from the root hold".
Read-only. `GIT_OPTIONAL_LOCKS=0` keeps `git status` from rewriting the index, so the check does not refresh the
tree's idle time. Any failure to observe raises `SourceCustodyUnknownError`; the caller then keeps the tree.
"""

from __future__ import annotations

import os
import subprocess

from node_retention.domain.errors import SourceCustodyUnknownError

# Dependency and build trees never hold a work tree of the job's own source; skipping them bounds the walk.
_SKIP_DIRS = frozenset({".git", "node_modules", ".venv", "__pycache__", ".tox", ".mypy_cache", ".pytest_cache"})


class GitCustody:
    def __init__(self, timeout_s: float = 60.0) -> None:
        self._timeout_s = timeout_s

    def unpreserved_work(self, path: str) -> str | None:
        for repo in self._work_trees(path):
            reason = self._repo_reason(repo)
            if reason is not None:
                return reason
        return None

    def _work_trees(self, path: str) -> list[str]:
        def fail(exc: OSError) -> None:
            raise SourceCustodyUnknownError(f"cannot walk {exc.filename!a}: {exc.strerror}") from exc

        repos: list[str] = []
        for dirpath, dirnames, filenames in os.walk(path, onerror=fail, followlinks=False):
            if ".git" in dirnames or ".git" in filenames:
                # `git status` judges the whole work tree; a repository nested inside it shows up as untracked.
                repos.append(dirpath)
                dirnames[:] = []
                continue
            dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS]
        return repos

    def _git(self, repo: str, *args: str) -> str:
        # Inherited GIT_* variables could point git at another repository; the ceiling stops discovery above `repo`.
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(GIT_OPTIONAL_LOCKS="0", GIT_CEILING_DIRECTORIES=os.path.dirname(repo), LC_ALL="C")
        try:
            proc = subprocess.run(
                ["git", "-c", "safe.directory=*", "-C", repo, *args],
                capture_output=True,
                text=True,
                timeout=self._timeout_s,
                env=env,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SourceCustodyUnknownError(f"git {args[0]} in {repo!a} failed: {exc}") from exc
        if proc.returncode != 0:
            raise SourceCustodyUnknownError(
                f"git {args[0]} in {repo!a} exited {proc.returncode}: {proc.stderr.strip()[:200]}"
            )
        return proc.stdout

    def _repo_reason(self, repo: str) -> str | None:
        if self._git(repo, "status", "--porcelain=v1", "--untracked-files=normal").strip():
            return f"Git work tree {repo} has uncommitted or untracked changes"
        # Every commit any ref or HEAD reaches (branches, tags, stash, detached HEAD) must also be reachable from a
        # remote-tracking ref; an empty repository has none and passes.
        if self._git(repo, "rev-list", "--max-count=1", "--all", "--not", "--remotes").strip():
            return f"Git work tree {repo} has commits, tags or stashes on no remote-tracking branch"
        return None
