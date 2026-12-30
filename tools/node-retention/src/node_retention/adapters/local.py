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
from fnmatch import fnmatch
from pathlib import Path, PurePosixPath

from node_retention.adapters.content_digest import content_sha256
from node_retention.domain.errors import (
    IncompleteProcessScanError,
    IncompleteTreeError,
    LedgerUnreadableError,
    LedgerWriteError,
    PartialPruneError,
    TreeChangedError,
)
from node_retention.domain.ledger_rows import check_row, malformed_row_hides_no_job, parsed_object
from node_retention.domain.models import StaleFiles, TreeStats
from node_retention.domain.mountinfo import parse_mountinfo
from node_retention.domain.protection import ProtectedData, ProtectedItem
from node_retention.domain.rules import FINISHED_EVENTS, in_use

_OCTAL = re.compile(r"\\([0-7]{3})")
# The row's own timestamp, readable even when the rest of the line is not JSON.
_ROW_TS = re.compile(r'^\{"ts":"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ)"')
# Work-tree files that git itself reads: a `.git` file (linked worktree, submodule) on every command, and every
# `.gitignore` for `ls-files --others --exclude-standard`.
GIT_METADATA_FILES = frozenset({".git", ".gitignore", ".gitattributes", ".gitmodules"})


def _plausible(stamp: float, changed: float, now: float) -> float:
    """A read or write time in the future was set by hand (tests do it) and would never age; the change time cannot be
    set, so it stands in (docs/adr/node_disk_retention_adr.md, "Reads and forged times (0.21.0)")."""
    return changed if stamp > now + 300 else stamp


class LocalFileSystem:
    def __init__(self, protected: ProtectedData) -> None:
        self._protected = protected

    def children(self, path: str) -> list[str]:
        try:
            with os.scandir(path) as it:
                return sorted(entry.path for entry in it)
        except FileNotFoundError:
            return []

    def find_dirs(self, path: str, names: list[str], max_depth: int) -> list[str]:
        found: list[str] = []
        try:
            root_dev = os.lstat(path).st_dev
        except FileNotFoundError:
            return []
        # A folder that cannot be listed is passed over: onerror=None skips it, so nothing in it is proposed.
        for current, dirs, _files in os.walk(path, followlinks=False):
            depth = len(Path(current).relative_to(path).parts) + 1
            keep: list[str] = []
            for name in sorted(dirs):
                full = os.path.join(current, name)
                if name == ".git" or os.path.islink(full):
                    continue
                try:
                    # Another filesystem mounted inside the tree is not the tree's to remove from.
                    if os.lstat(full).st_dev != root_dev:
                        continue
                except FileNotFoundError:
                    continue
                if any(fnmatch(name, glob) for glob in names):
                    found.append(full)
                elif depth < max_depth:
                    keep.append(name)
            dirs[:] = keep
        return sorted(found)

    def exists(self, path: str) -> bool:
        return os.path.lexists(path)

    def is_dir(self, path: str) -> bool:
        return os.path.isdir(path) and not os.path.islink(path)

    def owned_by_user_or_root(self, path: str) -> bool:
        uid = os.getuid()
        try:
            if os.lstat(path).st_uid != uid:
                return False
            stack = [path]
            while stack:
                with os.scandir(stack.pop()) as it:
                    for entry in it:
                        if entry.stat(follow_symlinks=False).st_uid not in (uid, 0):
                            return False
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
        except (FileNotFoundError, NotADirectoryError, PermissionError) as exc:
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

    def used_bytes(self, path: str) -> int:
        st = os.statvfs(path)
        return (st.f_blocks - st.f_bfree) * st.f_frsize

    def used_percent(self, path: str) -> float:
        st = os.statvfs(path)
        used = st.f_blocks - st.f_bfree
        return 100.0 * used / (used + st.f_bavail)

    def filesystem_type(self, path: str, mountinfo: str = "/proc/self/mountinfo") -> str | None:
        try:
            with open(mountinfo, encoding="utf-8", errors="surrogateescape") as handle:
                mounts = parse_mountinfo(handle.read())
        except (OSError, ValueError):
            return None
        real = PurePosixPath(os.path.realpath(path))
        holding = [mount for mount in mounts if real.is_relative_to(mount.point)]
        if not holding:
            return None
        # The last mount is the visible one. When a deeper one came before it, that one is hidden, unless the table is not
        # in the order of the mounts. The table alone cannot tell, so the type is unknown and the trees stay.
        last = holding[-1]
        return last.filesystem if all(len(m.point.parts) <= len(last.point.parts) for m in holding) else None

    def records_every_read(self, path: str, mountinfo: str = "/proc/self/mountinfo") -> bool:
        """The kernel prints `relatime` or `noatime` for every other mode; an unreadable table answers False."""
        options, best = "relatime", ""
        try:
            with open(mountinfo, encoding="utf-8") as handle:
                for line in handle:
                    fields = line.split()
                    point = _OCTAL.sub(lambda m: chr(int(m.group(1), 8)), fields[4])
                    # `>=`: a later mount on the same point covers the earlier one.
                    if (path == point or path.startswith(point.rstrip("/") + "/")) and len(point) >= len(best):
                        options, best = fields[5], point
        except OSError:
            return False
        return not {"relatime", "noatime"} & set(options.split(","))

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

    def times(self, path: str) -> tuple[int, int]:
        st = os.lstat(path)
        return st.st_atime_ns, st.st_mtime_ns

    def set_times(self, path: str, times: tuple[int, int]) -> None:
        os.utime(path, ns=times, follow_symlinks=False)

    def device(self, path: str) -> int:
        return os.lstat(path).st_dev

    def read_record(self, path: str) -> str | None:
        """Read up to 4 KiB with O_NOATIME, so the scan does not count as a use of the tree.

        O_NOATIME needs the file's owner; for a file of another user the record is not read (None): a plain
        read would refresh the atime and keep the tree alive for another idle window. Anything but a regular file is no
        record: a FIFO would block the run.
        """
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOATIME | os.O_NOFOLLOW | os.O_NONBLOCK)
        except (FileNotFoundError, PermissionError, IsADirectoryError, OSError):
            return None
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return None
            return os.read(fd, 4096).decode("utf-8", errors="replace")
        finally:
            os.close(fd)

    def read_cache_record(self, path: str) -> str | None:
        """Absent is optional; malformed, unreadable and non-regular markers fail explicitly."""
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOATIME | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return None
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise IncompleteTreeError("cache marker is not a regular file")
            raw = os.read(fd, 4097)
            if len(raw) > 4096:
                raise IncompleteTreeError("cache marker exceeds the 4096-byte record contract")
            return raw.decode("utf-8")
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
        size, newest_m, newest_a, newest_c, has_socket = 0, 0.0, 0.0, 0.0, False
        protected: ProtectedItem | None = None
        now = time.time()
        seen: set[tuple[int, int]] = set()
        stack: list[tuple[str, bool]] = [(path, False)]
        while stack:
            current, in_git_dir = stack.pop()
            try:
                st = os.lstat(current)
            except FileNotFoundError as exc:
                # An entry removed between the listing and its stat is activity, not an unknown; the root itself
                # missing is not (docs/adr/node_disk_retention_adr.md, "Trees that change while they are read").
                if current != path:
                    raise TreeChangedError(f"entry vanished while the tree was read: {current}") from exc
                raise IncompleteTreeError(f"cannot stat candidate tree entry: {current}") from exc
            except PermissionError as exc:
                raise IncompleteTreeError(f"cannot stat candidate tree entry: {current}") from exc
            is_dir = stat.S_ISDIR(st.st_mode)
            newest_m = max(newest_m, _plausible(st.st_mtime, st.st_ctime, now))
            newest_c = max(newest_c, st.st_ctime)
            has_socket = has_socket or stat.S_ISSOCK(st.st_mode)
            # Before the hard link shortcut below: a second link to a weight file is still a weight file.
            if protected is None and (is_dir or stat.S_ISREG(st.st_mode)):
                protected = self._protected.entry(current, is_dir=is_dir, size_bytes=st.st_size, digest=content_sha256)
            if stat.S_ISREG(st.st_mode):
                if not in_git_dir and os.path.basename(current) not in GIT_METADATA_FILES:
                    newest_a = max(newest_a, _plausible(st.st_atime, st.st_ctime, now))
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
                except FileNotFoundError as exc:
                    if current != path:
                        raise TreeChangedError(f"directory vanished while the tree was read: {current}") from exc
                    raise IncompleteTreeError(f"cannot list candidate tree directory: {current}") from exc
                except PermissionError as exc:
                    raise IncompleteTreeError(f"cannot list candidate tree directory: {current}") from exc
        return TreeStats(
            size_bytes=size, newest_mtime=newest_m, newest_atime=newest_a, newest_ctime=newest_c, has_socket=has_socket,
            protected=protected,
        )

    def _stale_paths(self, path: str, cutoff_ts: float, open_paths: set[str]) -> Iterator[tuple[str, os.stat_result]]:
        """Yield (file, stat) for regular singly linked files not read or written since the cutoff.

        Another user's file inside another user's directory is left out: its unlink would fail on every run.
        """
        uid = os.getuid()
        stack = [path]
        while stack:
            current = stack.pop()
            try:
                owns_directory = uid in (0, os.stat(current, follow_symlinks=False).st_uid)
                with os.scandir(current) as it:
                    entries = list(it)
            except (FileNotFoundError, NotADirectoryError, PermissionError) as exc:
                raise IncompleteTreeError(f"cannot list stale candidate directory: {current}") from exc
            if self._protected.whole_folder(current, (entry.name for entry in entries)) is not None:
                continue
            for entry in entries:
                try:
                    st = entry.stat(follow_symlinks=False)
                except (FileNotFoundError, PermissionError) as exc:
                    raise IncompleteTreeError(f"cannot stat stale candidate entry: {entry.path}") from exc
                is_dir = stat.S_ISDIR(st.st_mode)
                if self._protected.entry(entry.path, is_dir=is_dir, size_bytes=st.st_size, digest=content_sha256) is not None:
                    continue
                if is_dir:
                    stack.append(entry.path)
                elif (
                    stat.S_ISREG(st.st_mode)
                    and st.st_nlink == 1
                    and (owns_directory or st.st_uid == uid)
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


class JsonlLedger:
    """The node's append-only job ledger: written by every agent, read here to find running jobs."""

    def __init__(self, path: Path, malformed_tolerance_s: float | None = None) -> None:
        """`malformed_tolerance_s`: a malformed row whose own `ts` is older than this may be skipped, not fatal.

        Age alone proves nothing: a job can run for longer than the tolerance. An old row is skipped only when it
        cannot hide a running job (`malformed_row_hides_no_job`). A recent row, or one whose `ts` cannot be read, still
        fails closed. None keeps the strict behaviour.
        """
        self._path = path
        self._tolerance_s = malformed_tolerance_s
        self._cache_key: tuple[int, int] | None = None
        self._cache: list[dict[str, object]] = []
        self.skipped_lines: list[int] = []  # 1-based line numbers of malformed rows skipped by the last read

    def _is_old(self, line: str, ts: object = None) -> bool:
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

    def _parse(self, line: str, number: int) -> dict[str, object]:
        where = f"job ledger {self._path} line {number}"
        try:
            row = json.loads(line)
        except json.JSONDecodeError as exc:
            raise LedgerUnreadableError(f"{where} is not JSON: {exc}") from exc
        if not isinstance(row, dict):
            raise LedgerUnreadableError(f"{where} is not an object")
        check_row(row, where)
        return row

    def rows(self) -> list[dict[str, object]]:
        """Parse the ledger, re-reading only when its size or mtime changed.

        Fails closed: a missing or unreadable file, or a malformed row, raises `LedgerUnreadableError`. A row that
        parses but has a field of the wrong type raises `LedgerRowInvalidError` (docs/adr/node_disk_retention_adr.md,
        amendments 0.11.4 and 0.17.0). The one exception is a final line without its newline that is not yet valid
        JSON, which is a row another agent is still appending.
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
        malformed: list[tuple[int, str, LedgerUnreadableError]] = []
        finished_on: dict[str, int] = {}  # job id -> line of its last valid end or refused row
        for number, line in enumerate(complete, start=1):
            if not line.strip():
                continue
            try:
                row = self._parse(line, number)
            except LedgerUnreadableError as exc:
                malformed.append((number, line, exc))
                continue
            rows.append(row)
            if row.get("event") in FINISHED_EVENTS and isinstance(row.get("id"), str):
                finished_on[str(row["id"])] = number
        self.skipped_lines = []
        for number, line, exc in malformed:
            ended_later = {job_id for job_id, end in finished_on.items() if end > number}
            row = parsed_object(line)
            if not self._is_old(line, row.get("ts") if row else None) or not malformed_row_hides_no_job(line, ended_later):
                raise exc
            self.skipped_lines.append(number)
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
        # Every writer supplies a read boundary in the same append as its row. See docs/adr/node_disk_retention_adr.md.
        payload = ("\n" + json.dumps(row, separators=(",", ":")) + "\n").encode("utf-8")
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT
        if os.name == "nt":
            flags |= os.O_BINARY
        try:
            fd = os.open(self._path, flags, 0o666)
            try:
                written = os.write(fd, payload)
            finally:
                os.close(fd)
        except OSError as exc:
            raise LedgerWriteError(f"cannot append to job ledger {self._path}: {exc.strerror}") from exc
        if written != len(payload):
            raise LedgerWriteError(f"short write to job ledger {self._path}: {written} of {len(payload)} bytes")


class SystemClock:
    def now(self) -> float:
        return time.time()
