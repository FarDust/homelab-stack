"""Classify an lsof observation without turning incomplete coverage into absence."""

from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Protocol

from node_retention.domain.handles import NamespaceObservation
from node_retention.domain.lsof_fields import LsofReference, positive_records


class HandleStatus(StrEnum):
    IN_USE = "in_use"
    CLEAR = "clear"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class LsofObservation:
    returncode: int
    stdout: str
    stderr: str


@dataclass(frozen=True)
class HandleResult:
    status: HandleStatus
    reason: str
    namespace: NamespaceObservation | None = None
    lsof_references: tuple[LsofReference, ...] = ()


class LsofRunner(Protocol):
    def inspect(self, path: Path) -> LsofObservation: ...


class NamespaceCoverage(Protocol):
    def inspect(self, path: Path, *, observe: Callable[[], None]) -> NamespaceObservation: ...


class HandleScanner:
    def __init__(self, runner: LsofRunner, coverage: NamespaceCoverage) -> None:
        self._runner = runner
        self._coverage = coverage

    def inspect(self, path: Path) -> HandleResult:
        if not path.is_absolute() or ".." in path.parts:
            return HandleResult(HandleStatus.UNKNOWN, "target must be an absolute normalized path")
        result: LsofObservation | None = None
        attempted = False

        def observe() -> None:
            nonlocal attempted, result
            attempted = True
            try:
                result = self._runner.inspect(path)
            except (OSError, TimeoutError, UnicodeError):
                result = None

        try:
            observation = self._coverage.inspect(path, observe=observe)
        except (OSError, TimeoutError, ValueError, UnicodeError):
            observation = None
        bracketed = attempted
        if not attempted:
            observe()  # A positive still vetoes even without a trusted namespace.
        failure: str | None = "handle scan could not complete" if result is None else None
        if result is not None:
            positives = positive_records(result.stdout)
            if positives:
                reason = "one or more references were observed"
                if result.returncode != 0 or result.stderr:
                    reason += "; lsof also reported incomplete coverage"
                return HandleResult(HandleStatus.IN_USE, reason, lsof_references=positives)
            if result.returncode not in (0, 1):
                failure = "handle scan failed"
            elif result.stdout:
                failure = "handle scan output contains no complete positive record"
            elif result.returncode != 1:
                failure = "empty handle scan returned an unexpected status"
            elif result.stderr:
                failure = "handle scan reported incomplete coverage"
        if observation is None:
            return HandleResult(HandleStatus.UNKNOWN, "namespace coverage could not be verified")
        if observation.target != path:
            return HandleResult(HandleStatus.UNKNOWN, "namespace observation belongs to another target")
        if observation.references:
            return HandleResult(HandleStatus.IN_USE, "a target reference was observed through another namespace or alias",
                                observation)
        if failure is not None:
            return HandleResult(HandleStatus.UNKNOWN, failure, observation)
        if not bracketed:
            return HandleResult(HandleStatus.UNKNOWN, "no common inventory for both observations", observation)
        if not observation.complete:
            return HandleResult(HandleStatus.UNKNOWN, "complete target-aware namespace coverage is not established",
                                observation)
        return HandleResult(HandleStatus.CLEAR, "no references observed in the verified procfs namespace scope", observation)
