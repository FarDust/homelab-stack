"""Complete, fail-closed Linux process reference scans."""

from __future__ import annotations

import os
from collections.abc import Iterable
from enum import Enum, auto
from pathlib import Path

import psutil

from node_retention.domain.errors import IncompleteProcessScanError

_KERNEL_THREAD = 0x00200000
_ABSENT = (FileNotFoundError, ProcessLookupError)


class _ProcessState(Enum):
    LIVE = auto()
    LINKLESS = auto()
    EXITED = auto()


class ProcProcesses:
    """Read cwd, executable, descriptors and mappings for each observed process."""

    def __init__(self, proc_root: Path = Path("/proc")) -> None:
        self._proc_root = proc_root

    def open_paths(self) -> set[str]:
        paths: set[str] = set()
        for pid in self._proc_pids():
            paths.update(self._scan_process(pid))
        return {path.removesuffix(" (deleted)") for path in paths if path.startswith("/")}

    def _proc_pids(self) -> Iterable[int]:
        try:
            return [int(name) for name in os.listdir(self._proc_root) if name.isascii() and name.isdecimal()]
        except OSError as exc:
            raise IncompleteProcessScanError(f"cannot enumerate process IDs: {self._proc_root}") from exc

    @staticmethod
    def _require_exited(pid: int, base: Path, exc: OSError) -> None:
        # NoSuchProcess can also mean reuse. A new (or unknown) occupant must block pruning.
        try:
            psutil.Process(pid).status()
        except psutil.ZombieProcess as lookup_error:
            raise IncompleteProcessScanError(f"process remains during reference scan: {base}") from lookup_error
        except psutil.NoSuchProcess:
            try:
                base.stat()
            except _ABSENT:
                return
            except OSError as lookup_error:
                raise IncompleteProcessScanError(f"cannot verify process exit: {base}") from lookup_error
            raise IncompleteProcessScanError(f"process ID occupied after exit was reported: {base}") from exc
        except (psutil.AccessDenied, OSError) as lookup_error:
            raise IncompleteProcessScanError(f"cannot verify process exit: {base}") from lookup_error
        raise IncompleteProcessScanError(f"process remains during reference scan: {base}") from exc

    @staticmethod
    def _process_state(proc_dir: int) -> _ProcessState:
        stat_fd = os.open("stat", os.O_RDONLY, dir_fd=proc_dir)
        with os.fdopen(stat_fd, encoding="ascii") as handle:
            value = handle.read()
        _, terminator, fields = value.rpartition(") ")
        if not terminator:
            raise ValueError("missing process command terminator")
        parts = fields.split()
        state, flags = parts[0], int(parts[6])
        if len(state) != 1 or flags < 0:
            raise ValueError("invalid process state")
        if state in {"X", "x"}:
            return _ProcessState.EXITED
        if state == "Z" or flags & _KERNEL_THREAD:
            return _ProcessState.LINKLESS
        return _ProcessState.LIVE

    def _scan_process(self, pid: int) -> set[str]:
        base = self._proc_root / str(pid)
        try:
            # An open procfs directory never resolves to a new process that reuses the PID.
            # See docs/adr/node_disk_retention_adr.md.
            proc_dir = os.open(base, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except _ABSENT as exc:
            self._require_exited(pid, base, exc)
            return set()
        except OSError as exc:
            raise IncompleteProcessScanError(f"cannot open process directory: {base}") from exc
        try:
            for attempt in range(2):
                try:
                    paths = self._read_paths(proc_dir)
                    if not os.path.samestat(os.fstat(proc_dir), base.stat()):
                        raise IncompleteProcessScanError(f"process identity changed during scan: {base}")
                    return paths
                except _ABSENT as exc:
                    if attempt == 1:
                        self._require_exited(pid, base, exc)
                        return set()
                    # Read the same pinned process once more if a reference changed mid-scan.
                except (OSError, UnicodeError, ValueError, IndexError) as exc:
                    raise IncompleteProcessScanError(f"cannot inspect process references: {base}") from exc
        finally:
            os.close(proc_dir)
        raise IncompleteProcessScanError(f"process reference scan did not complete: {base}")

    @classmethod
    def _read_paths(cls, proc_dir: int) -> set[str]:
        paths: set[str] = set()
        linkless = False
        for link in ("cwd", "exe"):
            try:
                paths.add(os.readlink(link, dir_fd=proc_dir))
            except _ABSENT:
                if cls._process_state(proc_dir) is not _ProcessState.LINKLESS:
                    raise
                linkless = True
        fd_dir = os.open("fd", os.O_RDONLY | os.O_DIRECTORY, dir_fd=proc_dir)
        try:
            for fd in os.listdir(fd_dir):
                try:
                    paths.add(os.readlink(fd, dir_fd=fd_dir))
                except _ABSENT:
                    continue  # individual descriptors can close independently of the process
        finally:
            os.close(fd_dir)
        paths.update(cls._mapped_files(proc_dir))
        if linkless and cls._process_state(proc_dir) is not _ProcessState.LINKLESS:
            raise ProcessLookupError("linkless process state changed during reference scan")
        return paths

    @staticmethod
    def _mapped_files(proc_dir: int) -> set[str]:
        mapped: set[str] = set()
        maps_fd = os.open("maps", os.O_RDONLY, dir_fd=proc_dir)
        with os.fdopen(maps_fd, encoding="utf-8", errors="surrogateescape") as handle:
            for line in handle:
                fields = line.split(maxsplit=5)
                if len(fields) == 6 and fields[5].startswith("/"):
                    mapped.add(fields[5].rstrip("\n"))
        return mapped

    def is_alive(self, pid: int) -> bool:
        return (self._proc_root / str(pid)).exists()
