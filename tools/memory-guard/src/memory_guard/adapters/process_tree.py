"""What the descendants of a named root process (the Codex desktop app-server) hold."""

from __future__ import annotations

import psutil

from memory_guard.domain.errors import ProbeError
from memory_guard.domain.models import ProcessTreeUsage

NODE_NAMES = frozenset({"node.exe", "node"})


class PsutilProcessTreeProbe:
    def __init__(self, root_name: str = "codex.exe") -> None:
        self._root = root_name.lower()

    def usage(self) -> ProcessTreeUsage | None:
        """None when no root process runs. A process that exits while it is read is left out."""
        try:
            roots = {p.pid: p for p in psutil.process_iter() if _name(p) == self._root}
            found = [child for root in roots.values() for child in _descendants(root)]
        except (psutil.Error, OSError) as exc:
            raise ProbeError(f"cannot read the process table: {exc}") from exc
        if not roots:
            return None
        below = {p.pid: p for p in found if p.pid not in roots}
        node = [_private(p) for p in below.values() if _name(p) in NODE_NAMES]
        known = [value for value in node if value is not None]
        return ProcessTreeUsage(len(roots), len(below), sum(known), len(node) - len(known))


def _name(proc: psutil.Process) -> str:
    try:
        return (proc.name() or "").lower()
    except (psutil.Error, OSError):
        return ""


def _descendants(root: psutil.Process) -> list[psutil.Process]:
    # children() reads the parent map once. ppid() on Windows reads it again for every process.
    try:
        return root.children(recursive=True)
    except psutil.NoSuchProcess:
        return []


def _private(proc: psutil.Process) -> int | None:
    """Private bytes, 0 for a process that has exited, None when they cannot be read."""
    try:
        return proc.memory_info().private
    except psutil.NoSuchProcess:
        return 0
    except (psutil.Error, OSError, AttributeError):
        return None
