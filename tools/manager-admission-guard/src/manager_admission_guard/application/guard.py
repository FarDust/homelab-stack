"""Use case: admit, cap or refuse one ad-hoc container start."""

from collections.abc import Callable, Iterable
from dataclasses import asdict
from typing import Protocol

from manager_admission_guard.domain.policy import (
    Caps,
    Decision,
    HostSignals,
    Policy,
    StartedContainer,
    Verdict,
    counted,
    decide,
)


class EngineError(RuntimeError):
    """Raised by an Engine adapter when a Docker call fails."""


class ActionFailed(RuntimeError):
    """The decision was recorded but could not be applied to the container."""


class SignalSource(Protocol):
    def read(self) -> HostSignals: ...


class Engine(Protocol):
    def started_ids(self) -> Iterable[str]: ...
    def describe(self, container_id: str) -> StartedContainer | None: ...
    def running_adhoc_names(self) -> list[str]: ...
    def apply_caps(self, container_id: str, caps: Caps) -> None: ...
    def refuse(self, container_id: str) -> None: ...


class Ledger(Protocol):
    def record(self, row: dict[str, object]) -> None: ...


class AdmissionGuard:
    def __init__(
        self, policy: Policy, signals: SignalSource, engine: Engine, ledger: Ledger, clock: Callable[[], float]
    ) -> None:
        self._policy = policy
        self._signals = signals
        self._engine = engine
        self._ledger = ledger
        self._clock = clock

    def handle(self, container_id: str) -> Decision | None:
        container = self._engine.describe(container_id)
        if container is None:  # already gone (short --rm job); nothing to admit
            return None
        signals = self._signals.read()
        running = counted(self._policy, self._engine.running_adhoc_names())
        decision = decide(self._policy, signals, container, running)
        if decision.verdict is Verdict.IGNORE:
            return decision
        error: str | None = None
        try:
            if decision.verdict is Verdict.REFUSE:
                self._engine.refuse(container.id)
            elif decision.verdict is Verdict.ADMIT and decision.caps is not None:
                self._engine.apply_caps(container.id, decision.caps)
        except EngineError as exc:
            error = str(exc)
        self._ledger.record(
            {
                "ts": self._clock(),
                "container": container.id[:12],
                "name": container.name,
                "image": container.image,
                "verdict": decision.verdict.value,
                "reason": decision.reason,
                "caps": asdict(decision.caps) if decision.caps else None,
                "signals": asdict(signals),
                "error": error,
            }
        )
        if error is not None:
            raise ActionFailed(f"{decision.verdict.value} {container.name}: {error}")
        return decision

    def run(self, on_failure: Callable[[Exception], None]) -> None:
        """Handle starts until the event stream ends; per-container failures are reported and the loop goes on."""
        for container_id in self._engine.started_ids():
            try:
                self.handle(container_id)
            except (ActionFailed, EngineError) as exc:
                on_failure(exc)
