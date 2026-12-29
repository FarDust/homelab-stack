"""Match cwd, process root, exe, descriptors and memory maps by device/inode rather than namespace-local text."""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Iterator
from pathlib import Path

from node_retention.adapters.procfs.directory import thread_directory
from node_retention.adapters.procfs.path_identity import identity
from node_retention.domain.handles import FileIdentity, HandleReference, ThreadIdentity
from node_retention.domain.proc_stat import parse_proc_stat

_PINNED_MOUNT = re.compile(r"mnt:\[(\d+)\]$")


class ThreadReferences:
    def __init__(self, *, clock: Callable[[], float]) -> None:
        self._clock = clock

    def inspect(self, thread: ThreadIdentity, target: frozenset[FileIdentity], deadline: float, *,
                visible_mount_namespaces: frozenset[str], inspect_mappings: bool = True) -> tuple[list[HandleReference], list[str]]:
        found: list[HandleReference] = []
        issues: list[str] = []
        try:
            with thread_directory(thread) as base:
                found, issues = self._inspect_anchored(base, thread, target, deadline,
                                                       visible_mount_namespaces, inspect_mappings)
        except (OSError, ValueError) as exc:
            issues.append(f"thread {thread.tid}: proc directory could not be anchored ({type(exc).__name__})")
        return found, issues

    def _inspect_anchored(self, base: Path, thread: ThreadIdentity, target: frozenset[FileIdentity],
                          deadline: float, visible_mount_namespaces: frozenset[str],
                          inspect_mappings: bool) -> tuple[list[HandleReference], list[str]]:
        visible = Path(f"/proc/{thread.pid}/task/{thread.tid}")
        found: list[HandleReference] = []
        issues: list[str] = []
        try:
            before = parse_proc_stat((base / "stat").read_text(encoding="utf-8", errors="surrogateescape"))
            if before.pid != thread.tid or before.start_ticks != thread.start_ticks:
                raise ValueError("thread identity changed before reference scan")
            if thread.mount_namespace is not None and os.readlink(base / "ns/mnt") != thread.mount_namespace:
                raise ValueError("thread mount namespace changed before reference scan")
            for name in ("cwd", "root", "exe"):
                try:
                    key = identity((base / name).stat())
                    if key in target:
                        found.append(HandleReference(kind=name, pid=thread.pid, tid=thread.tid,
                                                     location=str(visible / name), identity=key))
                except OSError as exc:
                    if not isinstance(exc, FileNotFoundError) or not before.linkless:
                        issues.append(f"thread {thread.tid}: {name} could not be observed ({type(exc).__name__})")
            # Keep scandir's directory descriptor alive while inspecting entries, including our own fd table.
            try:
                self._descriptors(base, visible, thread, target, deadline, visible_mount_namespaces, found, issues)
            except (OSError, ValueError) as exc:
                issues.append(f"thread {thread.tid}: descriptor table incomplete ({type(exc).__name__})")
            if inspect_mappings:
                try:
                    found.extend(self._mappings(base, thread, target, deadline))
                except (OSError, ValueError) as exc:
                    issues.append(f"thread {thread.tid}: mapping table incomplete ({type(exc).__name__})")
            after = parse_proc_stat((base / "stat").read_text(encoding="utf-8", errors="surrogateescape"))
            if before.pid != after.pid or before.start_ticks != after.start_ticks or before.linkless != after.linkless:
                issues.append(f"thread {thread.tid}: state or identity changed during reference scan")
        except (OSError, ValueError, TimeoutError) as exc:
            issues.append(f"thread {thread.tid}: reference scan incomplete ({type(exc).__name__})")
        return found, issues

    def _descriptors(self, base: Path, visible: Path, thread: ThreadIdentity, target: frozenset[FileIdentity],
                     deadline: float, visible_mount_namespaces: frozenset[str],
                     found: list[HandleReference], issues: list[str]) -> None:
        with os.scandir(base / "fd") as descriptors:
            for descriptor in descriptors:
                if self._clock() > deadline:
                    raise TimeoutError("descriptor inspection budget expired")
                try:
                    key = identity(descriptor.stat(follow_symlinks=True))
                    if key in target:
                        found.append(HandleReference(kind="fd", pid=thread.pid, tid=thread.tid,
                                                     location=str(visible / "fd" / descriptor.name), identity=key))
                    observed = os.readlink(descriptor.path)
                    namespace = observed.removesuffix(" (deleted)")
                    pinned = _PINNED_MOUNT.fullmatch(namespace)
                    if pinned is not None and (int(pinned[1]) != key.inode or namespace not in visible_mount_namespaces):
                        issues.append(f"thread {thread.tid}: pinned mount namespace {namespace} has no verified thread view")
                    if observed in {"anon_inode:[io_uring]", "anon_inode:io_uring"}:
                        issues.append(f"thread {thread.tid}: io_uring registered-file coverage is not established")
                except FileNotFoundError:
                    # An fd closed during observation no longer supplies a live reference at that read.
                    continue
                except (OSError, ValueError) as exc:
                    issues.append(f"thread {thread.tid}: descriptor {descriptor.name} incomplete ({type(exc).__name__})")

    def _mappings(self, base: Path, thread: ThreadIdentity, target: frozenset[FileIdentity],
                  deadline: float) -> Iterator[HandleReference]:
        with (base / "maps").open(encoding="utf-8", errors="surrogateescape") as mappings:
            for line in mappings:
                if self._clock() > deadline:
                    raise TimeoutError("mapping inspection budget expired")
                fields = line.split(maxsplit=5)
                if len(fields) < 5:
                    raise ValueError("incomplete process mapping record")
                major, minor = (int(value, 16) for value in fields[3].split(":"))
                inode = int(fields[4])
                if inode < 0:
                    raise ValueError("invalid process mapping inode")
                if inode > 0 and FileIdentity(major=major, minor=minor, inode=inode) in target:
                    location = fields[5].rstrip("\n") if len(fields) == 6 else str(base / "maps")
                    yield HandleReference(kind="mmap", pid=thread.pid, tid=thread.tid, location=location,
                                          identity=FileIdentity(major=major, minor=minor, inode=inode))
