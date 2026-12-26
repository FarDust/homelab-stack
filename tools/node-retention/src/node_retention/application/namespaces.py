"""Combine target and process observations through injected ports, failing closed on gaps."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Protocol

from node_retention.domain.handles import MountView, NamespaceObservation, ProcessScan, TargetSnapshot


class TargetInventory(Protocol):
    def snapshot(self, target: Path, deadline: float) -> TargetSnapshot: ...


class NamespaceProcesses(Protocol):
    def scan(self, target: TargetSnapshot, deadline: float) -> ProcessScan: ...


class NamespaceInspector:
    def __init__(self, targets: TargetInventory, processes: NamespaceProcesses, *,
                 clock: Callable[[], float], expected_pid_namespace: str | None, budget_seconds: float) -> None:
        if not 0 < budget_seconds <= 300:
            raise ValueError("namespace inspection budget must be positive and at most 300 seconds")
        self._targets, self._processes = targets, processes
        self._clock, self._expected, self._budget = clock, expected_pid_namespace, budget_seconds

    def inspect(self, target: Path, *, observe: Callable[[], None] | None = None) -> NamespaceObservation:
        if self._expected is None:
            return NamespaceObservation(
                target=target, expected_pid_namespace=None, observed_pid_namespace=None,
                processes=0, threads=0, mount_namespaces=(), target_stable=False, census_stable=False,
                target_fingerprint_before=None, target_fingerprint_after=None,
                required_mount_views=frozenset(), observed_mount_views=frozenset(),
                references=(), issues=("expected host PID namespace is not configured",),
            )
        deadline = self._clock() + self._budget
        before = self._targets.snapshot(target, deadline)
        if before.target != target:
            raise ValueError("target inventory belongs to another path")
        if observe is not None:
            observe()
        processes = self._processes.scan(before, deadline)
        issues = list(processes.issues)
        if any(not thread.linkless and (thread.mount_namespace is None or thread.root_identity is None
                                        or thread.root_mount_id is None) for thread in processes.before):
            issues.append("a userspace thread lacks required namespace or process-root identity")
        try:
            after: TargetSnapshot | None = self._targets.snapshot(target, deadline)
        except (OSError, ValueError, TimeoutError, UnicodeError):
            after = None
            issues.append("target inventory could not be rechecked")
        required_views = frozenset(MountView(namespace=thread.mount_namespace, root_identity=thread.root_identity,
                                             root_mount_id=thread.root_mount_id)
                                   for thread in processes.before if thread.mount_namespace is not None
                                   and thread.root_identity is not None and thread.root_mount_id is not None)
        if required_views != frozenset(processes.mount_views):
            issues.append("not every observed process-root mount view was verified")
        expected_namespaces = {thread.mount_namespace for thread in processes.before if thread.mount_namespace is not None}
        if expected_namespaces != set(processes.mount_namespaces):
            issues.append("not every observed mount namespace was verified")
        if self._clock() > deadline:
            issues.append("namespace inspection exceeded its observation budget")
        if processes.pid_namespace_before != processes.pid_namespace_after:
            issues.append("observer PID namespace changed during inspection")
        if processes.pid_namespace_before != self._expected:
            issues.append("observer does not match the expected host PID namespace")
        stable = after is not None and before == after
        census_stable = bool(processes.before) and frozenset(processes.before) == frozenset(processes.after)
        if not stable:
            issues.append("target changed during inspection")
        if not census_stable:
            issues.append("process/thread census changed or could not be established")
        return NamespaceObservation(
            target=target, expected_pid_namespace=self._expected,
            observed_pid_namespace=processes.pid_namespace_before,
            processes=len({thread.pid for thread in processes.before}), threads=len(processes.before),
            mount_namespaces=processes.mount_namespaces, target_stable=stable, census_stable=census_stable,
            target_fingerprint_before=before.fingerprint, target_fingerprint_after=None if after is None else after.fingerprint,
            required_mount_views=tuple(sorted(required_views, key=lambda view: view.key)),
            observed_mount_views=tuple(sorted(processes.mount_views, key=lambda view: view.key)),
            references=processes.references, issues=tuple(issues),
        )
