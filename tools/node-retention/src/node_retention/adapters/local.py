"""Local filesystem, process table, ledger and clock adapters (Linux)."""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path

from node_retention.domain.errors import (
    IncompleteProcessScanError,
    IncompleteTreeError,
    LedgerRowInvalidError,
    LedgerUnreadableError,
    PartialPruneError,
)
from node_retention.domain.ledger_rows import check_row
from node_retention.domain.models import StaleFiles, TreeStats
from node_retention.domain.rules import in_use

_OCTAL = re.compile(r"\\([0-7]{3})")
# The row's own timestamp, readable even when the rest of the line is not JSON.
_ROW_TS = re.compile(r'^\{"ts":"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ)"')
# Work-tree files that git itself reads: a `.git` file (linked worktree, submodule) on every command, and every
# `.gitignore` for `ls-files --others --exclude-standard`.
GIT_METADATA_FILES = frozenset({".git", ".gitignore", ".gitattributes", ".gitmodules"})


class LocalFileSystem:
    def children(self, path: str) -> list[str]:
        try:
            with os.scandir(path) as it:
                return sorted(entry.path for entry in it)
        except FileNotFoundError:
            return []

    def exists(self, path: str) -> bool:
        return os.path.lexists(path)

    def is_dir(self, path: str) -> bool:
        return os.path.isdir(path) and not os.path.islink(path)

    def owned_throughout(self, path: str) -> bool:
        """True when the tree and everything below it belongs to this user; an unreadable part is not."""

        def refuse(error: OSError) -> None:
            raise IncompleteTreeError(f"cannot list {error.filename}") from error

        uid = os.getuid()
        try:
            if os.lstat(path).st_uid != uid:
                return False
            for current, dirs, files in os.walk(path, onerror=refuse):
                if any(os.lstat(os.path.join(current, name)).st_uid != uid for name in (*dirs, *files)):
                    return False
        except (FileNotFoundError, PermissionError) as exc:
            raise IncompleteTreeError(f"cannot verify ownership below {path}") from exc
        return True

    def owned_by_current_user(self, path: str) -> bool:
        try:
            return os.lstat(path).st_uid == os.getuid()
        except FileNotFoundError:
            return False  # vanished while listing: another process cleaned it first

    def free_bytes(self, path: str) -> int:
        st = os.statvfs(path)
        return st.f_bavail * st.f_frsize

    def resolve(self, path: str) -> str:
        return os.path.realpath(path)

    def mount_points(self, mountinfo: str = "/proc/self/mountinfo") -> set[str]:
        points: set[str] = set()
        with open(mountinfo, encoding="utf-8") as handle:
            for line in handle:
                # Field 5 is the mount point, with spaces and tabs escaped as octal ( , 	).
                raw = line.split()[4]
                points.add(_OCTAL.sub(lambda m: chr(int(m.group(1), 8)), raw))
        return points

    def device(self, path: str) -> int:
        return os.lstat(path).st_dev

    def read_record(self, path: str) -> str | None:
        """Read up to 4 KiB with O_NOATIME, so the scan does not count as a use of the tree.

        O_NOATIME needs the file's owner; for a file of another user the record is not read (None): a plain
        read would refresh the atime and keep the tree alive for another idle window.
        """
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOATIME | os.O_NOFOLLOW)
        except (FileNotFoundError, PermissionError, IsADirectoryError, OSError):
            return None
        try:
            return os.read(fd, 4096).decode("utf-8", errors="replace")
        finally:
            os.close(fd)

    def stats(self, path: str) -> TreeStats:
        """Allocated size plus newest mtime and atime.

        Only regular files contribute an atime: listing a directory or following a symlink updates those
        timestamps, so counting them would make the scan itself look like a recent use. Git metadata (files below
        a `.git` directory, a `.git` file of a linked worktree or submodule, `.gitignore`, `.gitattributes`,
        `.gitmodules`) contributes its mtime only: every git
        command reads it, the source custody check included, so its atime records the collector's own check rather
        than a use of the tree (docs/adr/node_disk_retention_adr.md, "Idle time ignores the collector's own reads").
        Hardlinked files are counted once (uv and npm caches hardlink heavily).
        """
        size, newest_m, newest_a, has_socket = 0, 0.0, 0.0, False
        seen: set[tuple[int, int]] = set()
        stack: list[tuple[str, bool]] = [(path, False)]
        while stack:
            current, in_git_dir = stack.pop()
            try:
                st = os.lstat(current)
            except (FileNotFoundError, PermissionError) as exc:
                raise IncompleteTreeError(f"cannot stat candidate tree entry: {current}") from exc
            is_dir = stat.S_ISDIR(st.st_mode)
            newest_m = max(newest_m, st.st_mtime)
            has_socket = has_socket or stat.S_ISSOCK(st.st_mode)
            if stat.S_ISREG(st.st_mode):
                if not in_git_dir and os.path.basename(current) not in GIT_METADATA_FILES:
                    newest_a = max(newest_a, st.st_atime)
                if st.st_nlink > 1:
                    if (st.st_dev, st.st_ino) in seen:
                        continue
                    seen.add((st.st_dev, st.st_ino))
            size += st.st_blocks * 512
            if is_dir:
                try:
                    with os.scandir(current) as it:
                        below_git = in_git_dir or (current != path and os.path.basename(current) == ".git")
                        stack.extend((entry.path, below_git) for entry in it)
                except (PermissionError, FileNotFoundError) as exc:
                    raise IncompleteTreeError(f"cannot list candidate tree directory: {current}") from exc
        return TreeStats(size_bytes=size, newest_mtime=newest_m, newest_atime=newest_a, has_socket=has_socket)

    def _stale_paths(self, path: str, cutoff_ts: float, open_paths: set[str]) -> Iterator[tuple[str, os.stat_result]]:
        """Yield (file, stat) for regular singly linked files not read or written since the cutoff."""
        stack = [path]
        while stack:
            current = stack.pop()
            try:
                with os.scandir(current) as it:
                    entries = list(it)
            except (FileNotFoundError, NotADirectoryError, PermissionError) as exc:
                raise IncompleteTreeError(f"cannot list stale candidate directory: {current}") from exc
            for entry in entries:
                try:
                    st = entry.stat(follow_symlinks=False)
                except (FileNotFoundError, PermissionError) as exc:
                    raise IncompleteTreeError(f"cannot stat stale candidate entry: {entry.path}") from exc
                if stat.S_ISDIR(st.st_mode):
                    stack.append(entry.path)
                elif (
                    stat.S_ISREG(st.st_mode)
                    and st.st_nlink == 1
                    and max(st.st_mtime, st.st_atime) < cutoff_ts
                    and entry.path not in open_paths
                ):
                    yield entry.path, st

    def stale_files(self, path: str, cutoff_ts: float) -> StaleFiles:
        size = count = 0
        for _, st in self._stale_paths(path, cutoff_ts, set()):
            size += st.st_blocks * 512
            count += 1
        return StaleFiles(size_bytes=size, count=count)

    def prune_stale_files(self, path: str, cutoff_ts: float, open_paths: Callable[[], set[str]]) -> int:
        freed = 0
        removed_path_bytes_hex: list[str] = []
        candidates = list(self._stale_paths(path, cutoff_ts, set()))
        for file_path, st in candidates:
            try:
                references = open_paths()
                current = os.lstat(file_path)
                unchanged = (current.st_dev, current.st_ino, current.st_mtime_ns, current.st_atime_ns) == (
                    st.st_dev, st.st_ino, st.st_mtime_ns, st.st_atime_ns
                )
                if (not unchanged or not stat.S_ISREG(current.st_mode) or current.st_nlink != 1
                    or max(current.st_mtime, current.st_atime) >= cutoff_ts or in_use(file_path, references)):
                    continue
                os.unlink(file_path)
            except (OSError, IncompleteProcessScanError) as exc:
                raise PartialPruneError(file_path, freed, removed_path_bytes_hex, ascii(exc)) from exc
            freed += current.st_blocks * 512
            removed_path_bytes_hex.append(os.fsencode(file_path).hex())
        return freed

    def remove(self, path: str) -> None:
        """Remove a file, a symlink (never its target) or a tree.

        `shutil.rmtree` uses the fd-based implementation on Linux: it does not follow symlinks inside the tree
        and is not fooled by a directory swapped for a symlink mid-walk. Entries that another process removed
        concurrently are not an error; the caller verifies that the path is gone.
        """
        if os.path.islink(path) or not os.path.isdir(path):
            try:
                os.unlink(path)
            except FileNotFoundError:
                return
            return

        def tolerate_vanished(func: object, failed: str, exc: BaseException) -> None:
            if not isinstance(exc, FileNotFoundError):
                raise exc

        shutil.rmtree(path, onexc=tolerate_vanished)


class ProcProcesses:
    @staticmethod
    def _require_gone(base: str, exc: OSError) -> None:
        try:
            os.stat(base)
        except (FileNotFoundError, ProcessLookupError):
            return
        except OSError as check_error:
            raise IncompleteProcessScanError(f"cannot verify process state: {base}") from check_error
        raise IncompleteProcessScanError(f"process reference vanished while process remains: {base}") from exc

    @staticmethod
    def _linkless_identity(base: str) -> tuple[str, int] | None:
        """Identify a kernel thread or zombie and its start time; unknown state fails closed."""
        try:
            stat = Path(base, "stat").read_text(encoding="ascii")
            end = stat.rfind(")")
            if end < 0:
                raise ValueError("missing command terminator")
            fields = stat[end + 2 :].split()
            state, flags, start = fields[0], int(fields[6]), int(fields[19])
            if len(state) != 1 or start < 0:
                raise ValueError("invalid process identity")
            return (state, start) if state == "Z" or flags & 0x00200000 else None
        except (OSError, UnicodeError, ValueError, IndexError) as exc:
            raise IncompleteProcessScanError(f"cannot verify process state: {base}") from exc
    def open_paths(self) -> set[str]:
        paths: set[str] = set()
        for pid in os.listdir("/proc"):
            if not pid.isdigit():
                continue
            base = f"/proc/{pid}"
            linkless_identity: tuple[str, int] | None = None
            for link in ("cwd", "exe"):
                try:
                    paths.add(os.readlink(f"{base}/{link}"))
                except PermissionError as exc:
                    raise IncompleteProcessScanError(f"cannot inspect process reference: {base}/{link}") from exc
                except (FileNotFoundError, ProcessLookupError) as exc:
                    try:
                        self._require_gone(base, exc)
                    except IncompleteProcessScanError as state_error:
                        if state_error.__cause__ is not exc:
                            raise
                        identity = self._linkless_identity(base)
                        if identity is None or (linkless_identity is not None and identity != linkless_identity):
                            raise
                        linkless_identity = identity
            try:
                descriptors = os.listdir(f"{base}/fd")
            except PermissionError as exc:
                raise IncompleteProcessScanError(f"cannot inspect process descriptors: {base}/fd") from exc
            except (FileNotFoundError, ProcessLookupError) as exc:
                self._require_gone(base, exc)
                continue
            for fd in descriptors:
                try:
                    paths.add(os.readlink(f"{base}/fd/{fd}"))
                except PermissionError as exc:
                    raise IncompleteProcessScanError(f"cannot inspect process descriptor: {base}/fd/{fd}") from exc
                except (FileNotFoundError, ProcessLookupError):
                    continue
            paths |= self._mapped_files(f"{base}/maps")
            if linkless_identity is not None and self._linkless_identity(base) != linkless_identity:
                raise IncompleteProcessScanError(f"process identity changed during scan: {base}")
        return {p.removesuffix(" (deleted)") for p in paths if p.startswith("/")}

    @staticmethod
    def _mapped_files(maps: str) -> set[str]:
        """Files mapped into memory: interpreters and shared libraries running out of a cache directory."""
        found: set[str] = set()
        try:
            with open(maps, encoding="utf-8", errors="surrogateescape") as handle:
                for line in handle:
                    parts = line.split(maxsplit=5)
                    if len(parts) == 6 and parts[5].startswith("/"):
                        found.add(parts[5].rstrip("\n"))
        except PermissionError as exc:
            raise IncompleteProcessScanError(f"cannot inspect process mappings: {maps}") from exc
        except (FileNotFoundError, ProcessLookupError) as exc:
            ProcProcesses._require_gone(str(Path(maps).parent), exc)
        return found

    def is_alive(self, pid: int) -> bool:
        return Path(f"/proc/{pid}").exists()


class JsonlLedger:
    """The node's append-only job ledger: written by every agent, read here to find running jobs."""

    def __init__(self, path: Path, malformed_tolerance_s: float | None = None) -> None:
        """`malformed_tolerance_s`: a malformed row whose own `ts` is older than this is skipped, not fatal.

        An old row cannot describe a job that still runs. A recent row, or one whose `ts` cannot be read, still
        fails closed. None keeps the strict behaviour.
        """
        self._path = path
        self._tolerance_s = malformed_tolerance_s
        self._cache_key: tuple[int, int] | None = None
        self._cache: list[dict[str, object]] = []
        self.skipped_lines: list[int] = []  # 1-based line numbers of malformed rows skipped by the last read

    def _tolerated(self, line: str, ts: object = None) -> bool:
        """True for a malformed row whose own `ts` (parsed, or read from the raw line) is older than the tolerance."""
        if self._tolerance_s is None:
            return False
        found = _ROW_TS.search(line)
        raw = ts if isinstance(ts, str) else (found.group(1) if found else None)
        if raw is None:
            return False
        try:
            stamp = datetime.strptime(raw, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
        except ValueError:
            return False
        return time.time() - stamp.timestamp() > self._tolerance_s

    def rows(self) -> list[dict[str, object]]:
        """Parse the ledger, re-reading only when its size or mtime changed.

        Fails closed: a missing or unreadable file, or a malformed row, raises `LedgerUnreadableError`. A row that
        parses but has a field of the wrong type raises `LedgerRowInvalidError` (docs/adr/node_disk_retention_adr.md,
        amendment 0.11.4). The one exception is a final line without its newline that is not yet valid JSON, which is
        a row another agent is still appending.
        """
        try:
            st = self._path.stat()
            key = (st.st_size, st.st_mtime_ns)
            if key == self._cache_key:
                return self._cache
            text = self._path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise LedgerUnreadableError(f"job ledger {self._path} is unreadable: {exc}") from exc
        lines = text.split("\n")
        complete, tail = lines[:-1], lines[-1]
        rows: list[dict[str, object]] = []
        self.skipped_lines = []
        for number, line in enumerate(complete, start=1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError as exc:
                if self._tolerated(line):
                    self.skipped_lines.append(number)
                    continue
                raise LedgerUnreadableError(f"job ledger {self._path} line {number} is not JSON: {exc}") from exc
            if not isinstance(row, dict):
                if self._tolerated(line):
                    self.skipped_lines.append(number)
                    continue
                raise LedgerUnreadableError(f"job ledger {self._path} line {number} is not an object")
            try:
                check_row(row, f"job ledger {self._path} line {number}")
            except LedgerRowInvalidError:
                if self._tolerated(line, row.get("ts")):
                    self.skipped_lines.append(number)
                    continue
                raise
            rows.append(row)
        if tail.strip():
            try:
                row = json.loads(tail)
            except json.JSONDecodeError:
                row = None  # torn final row of a concurrent append; it is complete on the next read
            if isinstance(row, dict):
                # A complete JSON object without its newline is a real row: it is checked like the others.
                check_row(row, f"job ledger {self._path} line {len(lines)}")
                rows.append(row)
        self._cache_key, self._cache = key, rows
        return rows

    def append(self, row: dict[str, object]) -> None:
        line = json.dumps(row, separators=(",", ":")) + "\n"
        # One O_APPEND write per row; the ledger is advisory and never a lock.
        with self._path.open("a", encoding="utf-8") as handle:
            handle.write(line)


class SystemClock:
    def now(self) -> float:
        return time.time()
