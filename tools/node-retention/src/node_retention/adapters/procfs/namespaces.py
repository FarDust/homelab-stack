"""Observe every visible process thread and mount namespace; psutil owns process enumeration."""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Callable
from pathlib import Path, PurePosixPath

import psutil

from node_retention.adapters.procfs.directory import thread_directory
from node_retention.adapters.procfs.namespace_files import inspect_namespace_file
from node_retention.adapters.procfs.path_identity import observe_directory
from node_retention.adapters.procfs.references import ThreadReferences
from node_retention.domain.handles import HandleReference, MountView, ProcessScan, TargetSnapshot, ThreadIdentity
from node_retention.domain.mountinfo import parse_mountinfo, pinned_mount_namespace, references_target
from node_retention.domain.proc_stat import parse_proc_stat

_NAMESPACE = re.compile(r"mnt:\[\d+\]$")


class LinuxNamespaces:
    def __init__(self, references: ThreadReferences, *, clock: Callable[[], float], max_threads: int) -> None:
        if max_threads < 1:
            raise ValueError("namespace inspection needs a positive thread limit")
        self._references, self._clock, self._max = references, clock, max_threads

    def _census(self, deadline: float) -> tuple[frozenset[ThreadIdentity], list[str]]:
        found: set[ThreadIdentity] = set()
        issues: list[str] = []
        try:
            pids = psutil.pids()
        except OSError as exc:
            return frozenset(), [f"process census unavailable ({type(exc).__name__})"]
        for pid in pids:
            if self._clock() > deadline:
                issues.append("process census observation budget expired")
                break
            try:
                threads = psutil.Process(pid).threads()
            except psutil.NoSuchProcess:
                continue
            except (psutil.AccessDenied, OSError):
                issues.append(f"process {pid}: thread census could not be read")
                continue
            for item in threads:
                if len(found) >= self._max or self._clock() > deadline:
                    return frozenset(found), [*issues, "thread census exceeded its observation limit"]
                base = Path(f"/proc/{pid}/task/{item.id}")
                try:
                    state = parse_proc_stat((base / "stat").read_text(encoding="utf-8", errors="surrogateescape"))
                    if state.pid != item.id:
                        raise ValueError("thread stat identity contradicts its proc path")
                    namespace: str | None
                    try:
                        namespace = os.readlink(base / "ns/mnt")
                    except FileNotFoundError:
                        if not state.linkless:
                            raise
                        namespace = None
                    if namespace is not None and not _NAMESPACE.fullmatch(namespace):
                        raise ValueError("invalid mount namespace identity")
                    try:
                        root = observe_directory(base / "root", follow_symlinks=True)
                    except FileNotFoundError:
                        if not state.linkless:
                            raise
                        root = None
                    found.add(ThreadIdentity(pid=pid, tid=item.id, start_ticks=state.start_ticks,
                                             proc_inode=base.stat().st_ino,
                                             mount_namespace=namespace, linkless=state.linkless,
                                             root_identity=None if root is None else root.file,
                                             root_mount_id=None if root is None else root.mount_id))
                except (OSError, ValueError):
                    issues.append(f"thread {item.id}: identity or namespace could not be observed")
        return frozenset(found), issues

    def scan(self, target: TargetSnapshot, deadline: float) -> ProcessScan:
        if not sys.platform.startswith("linux"):
            raise OSError("namespace inspection needs Linux procfs")
        before_scope = os.readlink("/proc/self/ns/pid")
        before, issues = self._census(deadline)
        try:
            proc_mounts = [mount for mount in parse_mountinfo(Path("/proc/self/mountinfo").read_text(
                               encoding="utf-8", errors="surrogateescape"))
                           if mount.point == PurePosixPath("/proc") and mount.filesystem == "proc"]
            if not proc_mounts or any(option.startswith("hidepid=") and option != "hidepid=0"
                                      for mount in proc_mounts for option in mount.options):
                issues.append("unrestricted procfs process enumeration was not established")
        except (OSError, ValueError) as exc:
            issues.append(f"observer mount table could not be verified ({type(exc).__name__})")
        representatives: dict[MountView, ThreadIdentity] = {}
        visible_namespaces = frozenset(thread.mount_namespace for thread in before if thread.mount_namespace is not None)
        references: list[HandleReference] = []
        tables: dict[MountView, tuple[ThreadIdentity, str]] = {}
        mapped_pids: set[int] = set()
        target_identities = frozenset(target.identities)
        for thread in sorted(before, key=lambda value: (value.pid, value.tid)):
            if self._clock() > deadline:
                issues.append("namespace inspection observation budget expired")
                break
            if thread.mount_namespace is not None and thread.root_identity is not None and thread.root_mount_id is not None:
                view = MountView(namespace=thread.mount_namespace, root_identity=thread.root_identity,
                                 root_mount_id=thread.root_mount_id)
                representatives.setdefault(view, thread)
            found, incomplete = self._references.inspect(thread, target_identities, deadline,
                                                        visible_mount_namespaces=visible_namespaces,
                                                        inspect_mappings=thread.pid not in mapped_pids)
            if not thread.linkless and not incomplete:
                mapped_pids.add(thread.pid)
            references.extend(found)
            issues.extend(incomplete)
        for view, thread in representatives.items():
            namespace = view.namespace
            try:
                if self._clock() > deadline:
                    raise TimeoutError("mount namespace observation budget expired")
                with thread_directory(thread) as base:
                    if os.readlink(base / "ns/mnt") != namespace:
                        raise ValueError("representative mount namespace changed")
                    root = observe_directory(base / "root", follow_symlinks=True)
                    if root.file != view.root_identity or root.mount_id != view.root_mount_id:
                        raise ValueError("representative process root view changed")
                    text = (base / "mountinfo").read_text(encoding="utf-8", errors="surrogateescape")
                mounts = parse_mountinfo(text)
                tables[view] = (thread, text)
                for mount in mounts:
                    if references_target(mount, target.roots):
                        references.append(HandleReference(kind="mount", pid=thread.pid, tid=thread.tid,
                            location=f"{namespace} mount={mount.mount_id} root={mount.root} point={mount.point}"))
                    try:
                        try:
                            pin = pinned_mount_namespace(mount)
                        except ValueError:
                            with thread_directory(thread) as base:
                                pin = inspect_namespace_file(mount, base / "root")
                        if pin is not None and pin not in visible_namespaces:
                            issues.append(f"{namespace}: namespace-file mount pins an unobserved mount namespace {pin}")
                    except (OSError, ValueError):
                        issues.append(f"{namespace}: namespace-file mount kind could not be verified")
            except (OSError, ValueError, TimeoutError) as exc:
                issues.append(f"{namespace}: mount table incomplete ({type(exc).__name__})")
        for view, (thread, original) in tables.items():
            namespace = view.namespace
            try:
                if self._clock() > deadline:
                    raise TimeoutError("mount namespace recheck budget expired")
                with thread_directory(thread) as base:
                    root = observe_directory(base / "root", follow_symlinks=True)
                    if (root.file != view.root_identity or root.mount_id != view.root_mount_id
                            or os.readlink(base / "ns/mnt") != namespace or (base / "mountinfo").read_text(
                            encoding="utf-8", errors="surrogateescape") != original):
                        issues.append(f"{namespace}: mount table changed during inspection")
            except (OSError, ValueError, TimeoutError) as exc:
                issues.append(f"{namespace}: mount table recheck incomplete ({type(exc).__name__})")
        after, after_issues = self._census(deadline)
        issues.extend(after_issues)
        try:
            after_scope: str | None = os.readlink("/proc/self/ns/pid")
        except OSError as exc:
            after_scope = None
            issues.append(f"observer PID namespace could not be rechecked ({type(exc).__name__})")
        return ProcessScan(pid_namespace_before=before_scope, pid_namespace_after=after_scope,
                           before=before, after=after, mount_namespaces=tuple(sorted({view.namespace for view in tables})),
                           mount_views=tuple(sorted(tables, key=lambda view: view.key)),
                           references=tuple(references), issues=tuple(issues))
