"""Classify an lsof observation without turning incomplete coverage into absence."""

from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Protocol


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


class LsofRunner(Protocol):
    def inspect(self, path: Path) -> LsofObservation: ...


class NamespaceCoverage(Protocol):
    def complete(self) -> bool: ...


class HandleScanner:
    def __init__(self, runner: LsofRunner, coverage: NamespaceCoverage) -> None:
        self._runner = runner
        self._coverage = coverage

    def inspect(self, path: Path) -> HandleResult:
        if not path.is_absolute() or ".." in path.parts:
            return HandleResult(HandleStatus.UNKNOWN, "target must be an absolute normalized path")
        try:
            result = self._runner.inspect(path)
        except (OSError, TimeoutError, UnicodeError):
            return HandleResult(HandleStatus.UNKNOWN, "handle scan could not complete")
        if result.stderr:
            return HandleResult(HandleStatus.UNKNOWN, "handle scan reported incomplete coverage")
        if result.returncode not in (0, 1):
            return HandleResult(HandleStatus.UNKNOWN, "handle scan failed")
        if result.stdout:
            if result.returncode != 0:
                return HandleResult(HandleStatus.UNKNOWN, "handle scan output conflicts with its status")
            return HandleResult(HandleStatus.IN_USE, "one or more references were observed")
        if result.returncode != 1:
            return HandleResult(HandleStatus.UNKNOWN, "empty handle scan returned an unexpected status")
        try:
            complete = self._coverage.complete()
        except (OSError, TimeoutError):
            return HandleResult(HandleStatus.UNKNOWN, "namespace coverage could not be verified")
        if complete is not True:
            return HandleResult(HandleStatus.UNKNOWN, "complete namespace coverage is not established")
        return HandleResult(HandleStatus.CLEAR, "no references observed in the verified namespace scope")
