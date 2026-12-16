"""Descendant counting for named root processes (the Codex desktop app-server), from one process-table pass."""

from __future__ import annotations

from collections import defaultdict, deque

import psutil

from memory_guard.domain.errors import ProbeError
from memory_guard.domain.models import ProcessTreeUsage

NODE_NAMES = frozenset({"node.exe", "node"})


class PsutilProcessTreeProbe:
    def __init__(self, root_name: str = "codex.exe") -> None:
        self._root = root_name.lower()

    def usage(self) -> ProcessTreeUsage | None:
        try:
            table = [(p.pid, p.ppid(), (p.name() or "").lower(), p) for p in psutil.process_iter()]
        except (psutil.Error, OSError) as exc:
            raise ProbeError(f"cannot read the process table: {exc}") from exc
        return count_descendants(
            [(pid, ppid, name) for pid, ppid, name, _ in table], self._root, lambda pid: _private(table, pid)
        )


def _private(table: list, pid: int) -> int | None:
    for row_pid, _, _, proc in table:
        if row_pid == pid:
            try:
                return proc.memory_info().private
            except (psutil.Error, AttributeError):
                return None
    return None


def count_descendants(rows: list[tuple[int, int, str]], root_name: str, private_of) -> ProcessTreeUsage | None:
    """Pure core: `rows` are (pid, ppid, lowercase name). Roots are never counted as their own descendants."""
    roots = {pid for pid, _, name in rows if name == root_name}
    if not roots:
        return None
    children: dict[int, list[int]] = defaultdict(list)
    names = {pid: name for pid, _, name in rows}
    for pid, ppid, _ in rows:
        children[ppid].append(pid)
    seen: set[int] = set()
    queue = deque(roots)
    while queue:
        for child in children.get(queue.popleft(), ()):
            if child not in seen and child not in roots:
                seen.add(child)
                queue.append(child)
    node_bytes, unreadable = 0, 0
    for pid in seen:
        if names[pid] not in NODE_NAMES:
            continue
        private = private_of(pid)
        if private is None:
            unreadable += 1
        else:
            node_bytes += private
    return ProcessTreeUsage(len(roots), len(seen), node_bytes, unreadable)
