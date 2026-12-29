"""Process table adapter (Linux /proc): the paths live processes hold through cwd, exe, descriptors and mappings."""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

from node_retention.domain.errors import IncompleteProcessScanError

# A pid that changes while it is read (an exit in progress, pid reuse) is read again up to this many times, then the
# scan fails closed; as decided in docs/adr/node_disk_retention_adr.md ("Process scan races (0.14.3)").
PROCESS_SCAN_ATTEMPTS = 3
_PF_KTHREAD = 0x00200000


# The kernel sets this before it drops the task's cwd, files and memory, and never clears it.
_PF_EXITING = 0x4


class ProcIdentity(NamedTuple):
    """What /proc/<pid>/stat says about a process.

    Only `start` (clock ticks since boot) identifies the process: pid reuse changes it. The scheduler state changes
    for a live process, and a kernel worker's comm carries its current workqueue, so neither is identity.
    """

    start: int
    state: str
    kthread: bool
    exiting: bool = False

    @property
    def linkless(self) -> bool:
        """Kernel threads, zombies and tasks past the start of their exit have no cwd or exe link by design."""
        return self.kthread or self.state == "Z" or self.exiting


class _Unsettled(Exception):
    """The pid changed while it was read; read it again."""


class ProcProcesses:
    def __init__(self, attempts: int = PROCESS_SCAN_ATTEMPTS) -> None:
        if attempts < 1:
            raise ValueError("process scan attempts must be at least 1")
        self._attempts = attempts

    def open_paths(self) -> set[str]:
        paths: set[str] = set()
        for pid in os.listdir("/proc"):
            if pid.isdigit():
                paths |= self._process_paths(f"/proc/{pid}")
        return {p.removesuffix(" (deleted)") for p in paths if p.startswith("/")}

    def is_alive(self, pid: int) -> bool:
        return Path(f"/proc/{pid}").exists()

    def _process_paths(self, base: str) -> set[str]:
        return self._settled(base, lambda: self._read_process(base))

    def _settled(self, base: str, read: Callable[[], set[str]]) -> set[str]:
        """Read a pid or one of its threads again while it changes underneath, up to the bound; then fail closed."""
        reason = ""
        for _ in range(self._attempts):
            try:
                return read()
            except _Unsettled as exc:
                reason = str(exc)
        raise IncompleteProcessScanError(f"{reason}: {base} (unsettled after {self._attempts} reads)")

    def _read_process(self, base: str, threads: bool = True) -> set[str]:
        """One read of one pid (or one thread when `threads` is false).

        Returns what it holds; a process that exits during the read keeps what was seen.
        """
        before = self._identity(base)
        if before is None:
            return set()
        paths: set[str] = set()
        for link in ("cwd", "exe"):
            try:
                paths.add(os.readlink(f"{base}/{link}"))
            except PermissionError as exc:
                raise IncompleteProcessScanError(f"cannot inspect process reference: {base}/{link}") from exc
            except (FileNotFoundError, ProcessLookupError):
                now = self._same_process(base, before)
                if now is None:
                    return paths
                if not now.linkless:
                    raise _Unsettled("process reference vanished while process remains") from None
        try:
            descriptors = os.listdir(f"{base}/fd")
        except PermissionError as exc:
            raise IncompleteProcessScanError(f"cannot inspect process descriptors: {base}/fd") from exc
        except (FileNotFoundError, ProcessLookupError):
            if self._same_process(base, before) is None:
                return paths
            raise _Unsettled("process descriptors vanished while process remains") from None
        for fd in descriptors:
            try:
                paths.add(os.readlink(f"{base}/fd/{fd}"))
            except PermissionError as exc:
                raise IncompleteProcessScanError(f"cannot inspect process descriptor: {base}/fd/{fd}") from exc
            except (FileNotFoundError, ProcessLookupError):
                continue
        try:
            paths |= self._mapped_files(f"{base}/maps")
        except (FileNotFoundError, ProcessLookupError):
            if self._same_process(base, before) is None:
                return paths
            raise _Unsettled("process mappings vanished while process remains") from None
        now = self._same_process(base, before)
        if threads and now is not None and now.linkless and not now.kthread:
            # A leader that called pthread_exit reads Z while its other threads run, and its own cwd, fd and maps are
            # empty; as decided in docs/adr/node_disk_retention_adr.md ("Zombie thread-group leaders (0.14.4)").
            paths |= self._thread_paths(base)
        return paths

    def _thread_paths(self, base: str) -> set[str]:
        """What the live threads of a zombie leader hold.

        Each thread has its own retry bound, so threads exiting in a busy pool reread only that thread, not the pid;
        as decided in docs/adr/node_disk_retention_adr.md ("Zombie thread-group leaders").
        """
        paths: set[str] = set()
        read: set[str] = set()
        for _ in range(self._attempts + 1):
            try:
                tids = {tid for tid in os.listdir(f"{base}/task") if tid.isdigit()} - read
            except PermissionError as exc:
                raise IncompleteProcessScanError(f"cannot inspect process threads: {base}/task") from exc
            except (FileNotFoundError, ProcessLookupError):
                if self._identity(base) is None:
                    return paths
                raise _Unsettled("process threads vanished while process remains") from None
            if not tids:
                return paths
            for tid in tids:
                thread = f"{base}/task/{tid}"
                paths |= self._settled(thread, lambda thread=thread: self._read_process(thread, threads=False))
            # A thread started after the listing may be the only one left holding a path: list again until none is new.
            read |= tids
        raise _Unsettled("process keeps starting threads")

    def _same_process(self, base: str, before: ProcIdentity) -> ProcIdentity | None:
        """The current identity, None once the process is gone; a reused pid is read again from the start."""
        now = self._identity(base)
        if now is not None and now.start != before.start:
            raise _Unsettled("process identity changed during scan")
        return now

    @staticmethod
    def _identity(base: str) -> ProcIdentity | None:
        """Parse /proc/<pid>/stat; None when the process no longer exists, unreadable or malformed fails closed."""
        try:
            text = Path(base, "stat").read_text(encoding="latin-1")
        except (FileNotFoundError, ProcessLookupError):
            return None
        except OSError as exc:
            raise IncompleteProcessScanError(f"cannot verify process state: {base}") from exc
        try:
            end = text.rfind(")")
            if end < 0:
                raise ValueError("missing command terminator")
            fields = text[end + 2 :].split()
            state, flags, start = fields[0], int(fields[6]), int(fields[19])
            if len(state) != 1 or start < 0:
                raise ValueError("invalid process identity")
        except (ValueError, IndexError) as exc:
            raise IncompleteProcessScanError(f"cannot verify process state: {base}") from exc
        return ProcIdentity(start=start, state=state, kthread=bool(flags & _PF_KTHREAD), exiting=bool(flags & _PF_EXITING))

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
        return found
