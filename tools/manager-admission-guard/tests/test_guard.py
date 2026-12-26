import re

import pytest

from manager_admission_guard.adapters.procfs import ProcfsError
from manager_admission_guard.application.guard import ActionFailed, AdmissionGuard, EngineError
from manager_admission_guard.domain.policy import Caps, HostSignals, Policy, RunningContainer, StartedContainer, Verdict

POLICY = Policy(2, 85.0, 10.0, 1 << 30, (re.compile(r"^pgtest-"),), Caps(128, 1_000_000_000, 1 << 30))


class Signals:
    def __init__(self, reading: HostSignals) -> None:
        self.reading = reading

    def read(self) -> HostSignals:
        return self.reading


class Engine:
    def __init__(self, containers: dict[str, StartedContainer], running: int, fail: bool = False) -> None:
        self.containers = containers
        self.running_count = running
        self.fail = fail
        self.capped: list[tuple[str, Caps]] = []
        self.stopped: list[str] = []

    def started_ids(self, since):
        self.since = since
        yield from self.containers

    def describe(self, container_id):
        return self.containers.get(container_id)

    def running(self):
        return [RunningContainer(f"r{i}", f"job{i}", {}) for i in range(self.running_count)]

    def apply_caps(self, container_id, caps):
        if self.fail:
            raise EngineError("update failed")
        self.capped.append((container_id, caps))

    def refuse(self, container_id):
        if self.fail:
            raise EngineError("stop failed")
        self.stopped.append(container_id)


class Ledger:
    def __init__(self) -> None:
        self.rows: list[dict[str, object]] = []

    def record(self, row):
        self.rows.append(row)


CALM = HostSignals(40.0, 0.0, 4 << 30)


def adhoc(cid: str, name: str) -> StartedContainer:
    return StartedContainer(cid, name, "postgres:17", {}, 0, 0)


def test_refused_test_job_is_stopped_and_recorded():
    engine = Engine({"c1": adhoc("c1", "pgtest-x-1")}, running=1)
    ledger = Ledger()
    decision = AdmissionGuard(POLICY, Signals(CALM), engine, ledger, lambda: 1.0).handle("c1")
    assert decision.verdict is Verdict.REFUSE
    assert engine.stopped == ["c1"]
    assert ledger.rows[0]["verdict"] == "refuse" and ledger.rows[0]["error"] is None


def test_admitted_job_is_capped():
    engine = Engine({"c2": adhoc("c2", "quirky_brown")}, running=1)
    AdmissionGuard(POLICY, Signals(CALM), engine, Ledger(), lambda: 1.0).handle("c2")
    assert engine.capped == [("c2", POLICY.caps)]


def test_vanished_container_is_not_recorded():
    ledger = Ledger()
    assert AdmissionGuard(POLICY, Signals(CALM), Engine({}, 0), ledger, lambda: 1.0).handle("gone") is None
    assert ledger.rows == []


def test_failed_action_is_recorded_and_raised_not_reported_as_success():
    engine = Engine({"c3": adhoc("c3", "pgtest-y")}, running=1, fail=True)
    ledger = Ledger()
    with pytest.raises(ActionFailed):
        AdmissionGuard(POLICY, Signals(CALM), engine, ledger, lambda: 1.0).handle("c3")
    assert ledger.rows[0]["error"] == "stop failed"


def test_run_reports_failures_and_continues():
    engine = Engine({"c4": adhoc("c4", "pgtest-a"), "c5": adhoc("c5", "pgtest-b")}, running=1, fail=True)
    failures: list[Exception] = []
    AdmissionGuard(POLICY, Signals(CALM), engine, Ledger(), lambda: 1.0).run(failures.append)
    assert len(failures) == 2


def test_reconcile_caps_running_jobs_instead_of_refusing():
    class Running(Engine):
        def running(self):
            return [
                RunningContainer("c6", "pgtest-old", {}),
                RunningContainer("s1", "svc.1", {"com.docker.swarm.task.id": "t"}),
            ]

    engine = Running({"c6": adhoc("c6", "pgtest-old")}, running=0)
    ledger = Ledger()
    AdmissionGuard(POLICY, Signals(CALM), engine, ledger, lambda: 1.0).reconcile(lambda exc: None)
    assert engine.stopped == [] and engine.capped == [("c6", POLICY.caps)]
    assert ledger.rows[0]["verdict"] == "admit" and "already running" in ledger.rows[0]["reason"]
    assert ledger.rows[0]["source"] == "reconcile"


def test_run_reconciles_then_follows_events_from_start_time():
    engine = Engine({"c7": adhoc("c7", "quirky")}, running=1)
    AdmissionGuard(POLICY, Signals(CALM), engine, Ledger(), lambda: 42.0).run(lambda exc: None)
    assert engine.since == 42.0


def test_signal_failure_inside_loop_stops_the_guard():
    class Broken:
        def read(self):
            raise ProcfsError("pressure/cpu: no 'some' line")

    engine = Engine({"c8": adhoc("c8", "x")}, running=0)
    with pytest.raises(ProcfsError):
        AdmissionGuard(POLICY, Broken(), engine, Ledger(), lambda: 1.0).run(lambda exc: None)
