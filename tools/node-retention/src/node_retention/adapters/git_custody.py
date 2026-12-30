"""Source custody of a job tree: does it hold Git work that exists nowhere else?

Decision record: docs/adr/node_disk_retention_adr.md, section "Tmpfs collection apart from the root hold".
Read-only. Any failure to observe raises `SourceCustodyUnknownError`; the caller then keeps the tree.

The trees are untrusted (job checkouts, container output), and their repository configuration can name commands. A
git command that converts work-tree content (`status`, `diff`, even a racy-clean index check) runs the repository's
clean or process filter, so none is used: git only lists the index, the HEAD tree, untracked names and commits, and
the work-tree bytes are hashed here. Content that a conversion would rewrite (autocrlf, LFS, ident) therefore reads as
changed, which keeps the tree. As further defence git runs with `core.fsmonitor`, hooks and every transport disabled
and, on Linux, through `setpriv` with every ambient and inheritable capability cleared.
"""

from __future__ import annotations

import errno
import hashlib
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from collections.abc import Set as AbstractSet
from typing import NamedTuple

from node_retention.adapters.git_servers import is_real_server, own_host_names
from node_retention.domain.errors import SourceCustodyUnknownError
from node_retention.domain.tree_record import RepositoryHead

_GITLINK = "160000"
_SYMLINK = "120000"
_EXECUTABLE = "100755"
_CHUNK = 1 << 20
_PULL_REQUEST_REF = re.compile(r"refs/remotes/pull/[0-9]+/(?:merge|head)")
# Work parked in the git directory that no ref reaches (an autostash) lives under these while an operation is open.
_OPEN_OPERATIONS = ("rebase-merge", "rebase-apply", "MERGE_AUTOSTASH")
_SAFE_CONFIG = (
    "-c", "safe.directory=*",
    "-c", "core.fsmonitor=false",
    "-c", f"core.hooksPath={os.devnull}",
    "-c", f"core.excludesFile={os.devnull}",
    "-c", "core.untrackedCache=false",
    "-c", "protocol.allow=never",
)  # fmt: skip


class _IndexEntry(NamedTuple):
    mode: str
    oid: str
    stage: str
    skip_worktree: bool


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


def _own_directory(path: str) -> bool:
    """True for a directory, False when absent. A link or junction would take the collector, which holds read
    capabilities, out of the repository, so it is unknown custody, as is any other kind of file."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise SourceCustodyUnknownError(f"cannot stat {path!a}: {exc.strerror}") from exc
    if not stat.S_ISDIR(st.st_mode) or os.path.isjunction(path):
        raise SourceCustodyUnknownError(f"{path!a} is not a plain directory")
    return True


def _records(output: bytes) -> list[tuple[list[str], str]]:
    """Parse NUL-terminated `<fields>\\t<path>` records."""
    parsed = []
    for record in output.split(b"\0"):
        if not record:
            continue
        head, tab, path = record.partition(b"\t")
        if not tab:
            raise SourceCustodyUnknownError(f"unexpected git listing record {record[:80]!r}")
        parsed.append((head.decode("ascii", "replace").split(), os.fsdecode(path)))
    return parsed


def _without_secrets(url: str) -> str:
    """The address without password, query or fragment: a job may put a token in it. An address that can be read in two
    ways is not shown at all."""
    scheme, mark, rest = url.partition("://")
    if not mark:
        user, at, address = url.rpartition("@")
        return address if at and ":" in user else url
    host, slash, tail = rest.partition("/")
    user, _, server = host.rpartition("@")
    _, colon, port = server.partition(":")
    if re.search("[?#]", user) or (colon and "@" in tail) or ("@" in server + tail and re.search("[?#]", server)) or (port and not re.match(r"\d+([?#]|$)", port)):
        return f"{scheme}://(address not shown)"
    cut = re.split("[?#]", server)[0]
    return f"{scheme}://{cut}" if cut != server else f"{scheme}://{server}{slash}{re.split('[?#]', tail)[0]}"


class GitCustody:
    def __init__(
        self,
        timeout_s: float = 60.0,
        drop_prefix: list[str] | None = None,
        own_hosts: AbstractSet[str] | None = None,
    ) -> None:
        self._timeout_s = timeout_s
        self._drop_prefix = drop_prefix
        self._own_hosts = own_host_names() if own_hosts is None else own_hosts

    def unpreserved_work(self, path: str) -> str | None:
        for kind, repo in self._repositories(path):
            if kind == "bare":
                return f"bare Git repository {repo!a}: its refs may be the only copy"
            reason = self._work_tree_reason(repo)
            if reason is not None:
                return reason
        return None

    def heads(self, path: str) -> list[RepositoryHead]:
        """The checked-out commit and remotes of every repository below `path`; raises when the tree cannot be walked.

        One that Git cannot read (a worktree whose repository is gone) is named with the reason: it is a record only. The
        rules that ask for source custody have already kept a tree with such a repository."""
        found = []
        for kind, repo in self._repositories(path):
            where = ("--git-dir=.",) if kind == "bare" else ()
            try:
                head = self._git(repo, *where, "rev-parse", "--verify", "--quiet", "HEAD", ok=(0, 1)).stdout.decode().strip()
                urls = self._git(repo, *where, "config", "--local", "--get-regexp", r"^remote\..*\.url$", ok=(0, 1)).stdout
            except SourceCustodyUnknownError as exc:
                found.append(RepositoryHead(path=repo, commit=None, unreadable=str(exc)))
                continue
            remotes = [_without_secrets(line.partition(" ")[2]) for line in os.fsdecode(urls).splitlines()]
            found.append(RepositoryHead(path=repo, commit=head or None, remotes=remotes))
        return found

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
            # Walk everything else, dependency directories included: a repository nested under an ignored directory
            # is not visible to the outer repository.
            dirnames[:] = [d for d in dirnames if d != ".git"]
        return found

    def _git(
        self, repo: str, *args: str, ok: tuple[int, ...] = (0,), user_config: bool = False
    ) -> subprocess.CompletedProcess[bytes]:
        # Inherited GIT_* variables could point git at another repository; the ceiling stops discovery above `repo`.
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(
            GIT_ALLOW_PROTOCOL="",  # outranks any `protocol.<name>.allow` the repository sets
            GIT_CEILING_DIRECTORIES=os.path.dirname(repo),
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_CONFIG_NOSYSTEM="1",
            GIT_NO_LAZY_FETCH="1",
            GIT_NO_REPLACE_OBJECTS="1",
            GIT_OPTIONAL_LOCKS="0",
            GIT_TERMINAL_PROMPT="0",
            LC_ALL="C",
        )
        if user_config:
            del env["GIT_CONFIG_GLOBAL"], env["GIT_CONFIG_NOSYSTEM"]
        prefix = _default_drop_prefix() if self._drop_prefix is None else self._drop_prefix
        try:
            proc = subprocess.run(
                [*prefix, "git", *_SAFE_CONFIG, "-C", repo, f"--work-tree={repo}", *args],
                capture_output=True,
                timeout=self._timeout_s,
                env=env,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SourceCustodyUnknownError(f"git {args[0]} in {repo!a} failed: {exc}") from exc
        if proc.returncode not in ok:
            stderr = proc.stderr.decode("utf-8", "replace").strip()[:200]
            raise SourceCustodyUnknownError(f"git {args[0]} in {repo!a} exited {proc.returncode}: {stderr!a}")
        return proc

    def _work_tree_reason(self, repo: str) -> str | None:
        changed = f"Git work tree {repo!a} has uncommitted or untracked changes"
        index = self._index(repo)
        if any(entry.stage != "0" for entry in index.values()):
            return f"{changed}: unmerged paths"
        if {path: (entry.mode, entry.oid) for path, entry in index.items()} != self._head_tree(repo):
            return f"{changed}: the index differs from HEAD"
        deadline = time.monotonic() + self._timeout_s
        for path, entry in index.items():
            if not self._matches_work_tree(repo, path, entry, deadline):
                return f"{changed}: {path!a} differs from the index"
        untracked = self._git(
            repo, "ls-files", "-z", "--others", "--exclude-standard", "--directory", "--no-empty-directory"
        )
        if untracked.stderr.strip():
            # git exits 0 after "could not open directory": the listing is incomplete.
            stderr = untracked.stderr.decode("utf-8", "replace").strip()[:200]
            raise SourceCustodyUnknownError(f"untracked listing of {repo!a} is incomplete: {stderr!a}")
        if untracked.stdout:
            return f"{changed}: untracked files"
        if self._has_unpushed(repo):
            return f"Git work tree {repo!a} has commits, tags or stashes on no remote-tracking branch of a real Git server"
        return self._git_dir_reason(repo)

    def _has_unpushed(self, repo: str, *git_dir: str) -> bool:
        """Every commit any ref or HEAD reaches (branches, tags, stash, detached HEAD) must also be reachable from a
        branch of a real server; an empty repository has none and passes."""
        names = os.fsdecode(self._git(repo, *git_dir, "remote").stdout).splitlines()
        servers = self._server_remotes(repo, names, *git_dir)
        # Without a name, `--remotes` would mean every remote.
        saved = [f"--remotes={name}" for name in servers]
        if names and servers == names and not any(name.partition("/")[0] == "pull" for name in names):
            saved += self._pull_request_refs(repo, *git_dir)
        listing = self._git(repo, *git_dir, "rev-list", "--max-count=1", "--all", *(["--not", *saved] if saved else []))
        return bool(listing.stdout.strip())

    def _pull_request_refs(self, repo: str, *git_dir: str) -> list[str]:
        """`actions/checkout` stores the pull request it fetched here, below no remote's name. Such a ref does not say which
        remote it came from, so it counts only where every remote is a server."""
        listed = self._git(repo, *git_dir, "for-each-ref", "--format=%(refname)", "refs/remotes/pull/").stdout
        return [ref for ref in os.fsdecode(listed).splitlines() if _PULL_REQUEST_REF.fullmatch(ref)]

    def _server_remotes(self, repo: str, names: list[str], *git_dir: str) -> list[str]:
        """The remotes whose every address, after `insteadOf`, is a real server. Git moves their branches only after a
        fetch or a push, and a push may go to its own address (`pushurl`). As decided in
        docs/adr/node_disk_retention_adr.md, "Real Git servers"."""
        found = []
        for name in names:
            # The name becomes a pattern below: it must not reach the branches of another remote.
            if re.search(r"[*?\[\\]", name) or any(other.startswith(f"{name}/") for other in names):
                continue
            urls: list[str] = []
            for way in ((), ("--push",)):
                # The rewriting rules of the user count too. This command reads settings and starts nothing.
                shown = self._git(
                    repo, *git_dir, "remote", "get-url", *way, "--all", "--", name, ok=(0, 2, 128), user_config=True
                )
                urls += os.fsdecode(shown.stdout).splitlines() if shown.returncode == 0 else [""]
            if urls and all(is_real_server(url, self._own_hosts) for url in urls):
                found.append(name)
        return found

    def _git_dir_reason(self, repo: str) -> str | None:
        git_dir = os.fsdecode(self._git(repo, "rev-parse", "--absolute-git-dir").stdout.rstrip(b"\r\n"))
        if not git_dir:
            raise SourceCustodyUnknownError(f"git reported no git directory for {repo!a}")
        linked = os.path.join(git_dir, "worktrees")
        try:
            names = os.listdir(linked) if _own_directory(linked) else []
        except OSError as exc:
            raise SourceCustodyUnknownError(f"cannot list {linked!a}: {exc.strerror}") from exc
        for directory in (git_dir, *(os.path.join(linked, name) for name in names)):
            for marker in _OPEN_OPERATIONS:
                if os.path.lexists(os.path.join(directory, marker)):
                    return f"Git work tree {repo!a} has an operation in progress ({marker})"
        # `submodule deinit` leaves the submodule repository, with its local commits, only under `modules`.
        for module in self._module_dirs(os.path.join(git_dir, "modules")):
            if self._has_unpushed(module, "--git-dir=."):
                return f"submodule repository {module!a} has commits, tags or stashes on no remote-tracking branch of a real Git server"
        return None

    def _module_dirs(self, modules: str) -> list[str]:
        if not _own_directory(modules):
            return []
        deadline = time.monotonic() + self._timeout_s

        def fail(exc: OSError) -> None:
            raise SourceCustodyUnknownError(f"cannot walk {exc.filename!a}: {exc.strerror}") from exc

        found = []
        for dirpath, dirnames, filenames in os.walk(modules, onerror=fail, followlinks=False):
            if time.monotonic() > deadline:
                raise SourceCustodyUnknownError(f"walking {modules!a} exceeded {self._timeout_s:g} s")
            if "HEAD" in filenames and "objects" in dirnames:
                found.append(dirpath)
                dirnames[:] = [d for d in dirnames if d == "modules"]
        return found

    def _index(self, repo: str) -> dict[str, _IndexEntry]:
        entries: dict[str, _IndexEntry] = {}
        for fields, path in _records(self._git(repo, "ls-files", "-z", "--stage", "-t").stdout):
            if len(fields) != 4:
                raise SourceCustodyUnknownError(f"unexpected index record for {path!a} in {repo!a}")
            tag, mode, oid, stage_no = fields
            entries[path] = _IndexEntry(mode, oid, stage_no, tag.upper() == "S")
        return entries

    def _head_tree(self, repo: str) -> dict[str, tuple[str, str]]:
        if self._git(repo, "rev-parse", "--verify", "--quiet", "HEAD", ok=(0, 1)).returncode == 1:
            return {}  # unborn branch: any index entry is uncommitted
        tree: dict[str, tuple[str, str]] = {}
        for fields, path in _records(self._git(repo, "ls-tree", "-r", "-z", "--full-tree", "HEAD").stdout):
            if len(fields) != 3:
                raise SourceCustodyUnknownError(f"unexpected tree record for {path!a} in {repo!a}")
            tree[path] = (fields[0], fields[2])
        return tree

    def _matches_work_tree(self, repo: str, name: str, entry: _IndexEntry, deadline: float) -> bool:
        """True when the bytes on disk are exactly the indexed blob. No index flag is trusted for a present file."""
        parts = name.split("/")
        if os.path.isabs(name) or any(part in ("", ".", "..") for part in parts):
            raise SourceCustodyUnknownError(f"index path {name!a} of {repo!a} leaves the repository")
        path = os.path.join(repo, *parts)
        self._check_deadline(deadline, path)
        # A parent swapped for a link would make the collector read outside the tree; to git the file is gone.
        expected = os.path.join(os.path.realpath(repo), *parts[:-1])
        if os.path.normcase(os.path.realpath(os.path.dirname(path))) != os.path.normcase(os.path.normpath(expected)):
            return False
        try:
            try:
                st = os.lstat(path)
            except FileNotFoundError:
                # a missing submodule loses nothing; a missing file is a deletion unless sparse checkout left it out
                return entry.mode == _GITLINK or entry.skip_worktree
            except NotADirectoryError:
                return False
            if entry.mode == _GITLINK:
                # A checked-out submodule is found by the walk; anything else in its place belongs to no repository.
                if not stat.S_ISDIR(st.st_mode):
                    return False
                return not os.listdir(path) or os.path.lexists(os.path.join(path, ".git"))
            if entry.mode == _SYMLINK and stat.S_ISLNK(st.st_mode):
                target = os.fsencode(os.readlink(path))
                digest = _blob_hash(entry.oid, len(target))
                digest.update(target)
                return digest.hexdigest() == entry.oid
            if not stat.S_ISREG(st.st_mode):
                return False
            if os.name == "posix" and entry.mode != _SYMLINK:
                if bool(st.st_mode & stat.S_IXUSR) != (entry.mode == _EXECUTABLE):
                    return False
            return self._file_hash(path, entry.oid, deadline) == entry.oid
        except OSError as exc:
            raise SourceCustodyUnknownError(f"cannot read {path!a}: {exc.strerror}") from exc

    def _file_hash(self, path: str, oid: str, deadline: float) -> str | None:
        """Blob id of a regular file; None when it stopped being one or shrank while it was read."""
        # Non-blocking and no-follow: the path may have been swapped for a FIFO or a link since the lstat.
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        with os.fdopen(_open_without_atime(path, flags), "rb") as handle:
            st = os.fstat(handle.fileno())
            if not stat.S_ISREG(st.st_mode):
                return None
            digest, left = _blob_hash(oid, st.st_size), st.st_size
            while left > 0:
                self._check_deadline(deadline, path)
                chunk = handle.read(min(_CHUNK, left))
                if not chunk:
                    return None
                digest.update(chunk)
                left -= len(chunk)
        return digest.hexdigest()

    def _check_deadline(self, deadline: float, path: str) -> None:
        if time.monotonic() > deadline:
            raise SourceCustodyUnknownError(f"hashing the work tree exceeded {self._timeout_s:g} s at {path!a}")


def _open_without_atime(path: str, flags: int) -> int:
    """Open with O_NOATIME so hashing the tree does not count as a use of it on the next run.

    O_NOATIME needs the file's owner (or CAP_FOWNER, which the collector does not hold): for another user's file the
    kernel answers EPERM and the file is opened plainly, which may refresh its atime. That residual is recorded in
    docs/adr/node_disk_retention_adr.md, "Idle time ignores the collector's own reads".
    """
    noatime = getattr(os, "O_NOATIME", 0)
    if noatime:
        try:
            return os.open(path, flags | noatime)
        except PermissionError as exc:
            if exc.errno != errno.EPERM:
                raise
    return os.open(path, flags)


def _blob_hash(oid: str, size: int):
    """A Git blob hash primed for `size` bytes, in the repository's object format (SHA-1 or SHA-256, by id length)."""
    digest = hashlib.sha256() if len(oid) == 64 else hashlib.sha1(usedforsecurity=False)
    digest.update(b"blob %d\0" % size)
    return digest
