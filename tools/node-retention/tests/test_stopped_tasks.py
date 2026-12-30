"""Stopped Swarm task copies go only with a steady replacement and stored logs."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from node_retention.adapters.docker_tasks import DockerTasks
from node_retention.application.applying import Applier
from node_retention.application.planning import Planner, Ports
from node_retention.config import Settings
from node_retention.domain.errors import TaskLookupError
from node_retention.domain.models import Outcome
from node_retention.domain.tasks import TaskContainer
from tests.fakes import (
    GIB,
    HOUR,
    NOW,
    PROTECTED,
    FakeClock,
    FakeCustody,
    FakeDocker,
    FakeFs,
    FakeJobs,
    FakeLedger,
    FakeProcs,
    FakePublisher,
    FakeTasks,
    make_settings,
)

OLD, NEW = "a" * 64, "b" * 64


def copy(cid: str, *, age_h: float, stopped_h: float | None = None, slot: str = "1", **extra: object) -> TaskContainer:
    fields: dict[str, object] = {
        "container_id": cid, "name": f"web.{slot}.task{cid[0]}", "service_id": "svc", "task_id": f"task{cid[0]}",
        "status": "running" if stopped_h is None else "exited", "created_at": NOW - age_h * HOUR,
        "started_at": NOW - age_h * HOUR, "finished_at": None if stopped_h is None else NOW - stopped_h * HOUR,
    }
    return TaskContainer.model_validate(fields | extra)


def wire(tmp: Path, tasks: FakeTasks, service: str | None = "logs") -> tuple[Settings, Ports]:
    ports = Ports(
        fs=FakeFs(100 * GIB), procs=FakeProcs(), docker=FakeDocker(), clock=FakeClock(), jobs=FakeJobs(FakeLedger()),
        custody=FakeCustody(), tasks=tasks,
    )
    return make_settings(tmp, stopped_task_log_service=service), ports


def planned(tmp: Path, tasks: FakeTasks, service: str | None = "logs") -> list[str]:
    settings, ports = wire(tmp, tasks, service)
    return [c.path for c in Planner(settings, ports).build().candidates if c.action == "docker_container_remove"]


@pytest.mark.parametrize(
    ("old", "new", "goes"),
    [
        ({}, {}, True),
        ({}, {"health": "healthy"}, True),
        ({"stopped_h": 0.5}, {}, False),
        ({}, {"health": "starting"}, False),
        ({}, {"health": "unhealthy"}, False),
        ({}, {"started_at": NOW - 300}, False),
        ({}, {"status": "restarting"}, False),
        ({}, {"slot": "2"}, False),
        ({}, {"service_id": "other"}, False),
        ({}, {"age_h": 9}, False),  # older than the stopped one: not its replacement
        ({"status": "created"}, {}, False),
    ],
)
def test_a_copy_needs_a_steady_newer_container_of_its_slot(
    tmp_path: Path, old: dict[str, object], new: dict[str, object], goes: bool
) -> None:
    tasks = FakeTasks([copy(OLD, **{"age_h": 5, "stopped_h": 2, **old}), copy(NEW, **{"age_h": 2, **new})])
    assert planned(tmp_path, tasks) == ([f"docker:container:{OLD}"] if goes else [])


def test_missing_logs_or_no_log_service_keep_the_copy(tmp_path: Path) -> None:
    tasks = FakeTasks([copy(OLD, age_h=5, stopped_h=2), copy(NEW, age_h=2)])
    assert planned(tmp_path, tasks, service=None) == []
    tasks.unlogged = {OLD}
    assert planned(tmp_path, tasks) == []


def test_apply_looks_again_before_it_removes(tmp_path: Path) -> None:
    for replacement_dies in (False, True):
        tasks = FakeTasks([copy(OLD, age_h=5, stopped_h=2), copy(NEW, age_h=2)])
        settings, ports = wire(tmp_path, tasks)
        plan = Planner(settings, ports).build()
        if replacement_dies:
            tasks.items[NEW] = copy(NEW, age_h=2, stopped_h=0.01)
        manifest = Applier(settings, ports, FakeLedger(), FakePublisher()).apply(plan, "r", 1)
        entry = next(e for e in manifest.entries if e.candidate.action == "docker_container_remove")
        assert (entry.outcome, tasks.removed) == (
            (Outcome.SKIPPED_RECENT, []) if replacement_dies else (Outcome.DELETED, ["web.1.taska"])
        )


class Cli:
    """Answers `subprocess.run` for the docker binary from canned output."""

    def __init__(self, answers: dict[str, tuple[int, str, str]]) -> None:
        self.answers, self.calls = answers, []

    def __call__(self, args: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        self.calls.append(args[1:])
        code, out, err = self.answers[args[1]]
        return subprocess.CompletedProcess(args, code, out, err)


STAMP, NS = "2026-12-29T19:56:10.976207774Z", "1798574170976207774"


def loki(at: str = NS, cid: str = OLD) -> str:
    return json.dumps({"data": {"result": [{"stream": {}, "values": [[at, json.dumps({"container_id": cid})]]}]}})


@pytest.mark.parametrize(
    ("logs", "answer", "kept"),
    [
        ((0, f"{STAMP} bye\n", ""), (0, loki(), ""), True),
        ((0, "", f"{STAMP} bye\n"), (0, loki(), ""), True),
        ((0, "", ""), (1, "", ""), True),  # it never logged
        ((0, f"{STAMP} bye\n", ""), (0, loki(at="1798574170976207000"), ""), False),
        ((0, f"{STAMP} bye\n", ""), (0, loki(cid=NEW), ""), False),
        ((0, f"{STAMP} bye\n", ""), (0, '{"data":{"result":[]}}', ""), False),
        ((0, f"{STAMP} bye\n", ""), (1, "", "refused"), False),
        ((0, "no stamp here\n", ""), (0, loki(), ""), False),
        ((1, "", "log driver does not support reading"), (0, loki(), ""), False),
    ],
)
def test_logs_count_as_kept_only_with_the_exact_last_line(
    monkeypatch: pytest.MonkeyPatch, logs: tuple[int, str, str], answer: tuple[int, str, str], kept: bool
) -> None:
    monkeypatch.setattr(subprocess, "run", Cli({"logs": logs, "ps": (0, "store\n", ""), "run": answer}))
    monkeypatch.setattr(DockerTasks, "_first_line", lambda self, cid: f"{STAMP} hello")
    assert DockerTasks("busybox", "logs", PROTECTED).logs_kept(OLD) is kept


def test_a_missing_first_line_means_the_logs_are_not_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(subprocess, "run", Cli({"logs": (0, f"{STAMP} bye", ""), "ps": (0, "store", ""), "run": (0, loki(), "")}))
    monkeypatch.setattr(DockerTasks, "_first_line", lambda self, cid: "2026-12-29T18:00:00.5Z hello")
    assert DockerTasks("busybox", "logs", PROTECTED).logs_kept(OLD) is False


@pytest.mark.skipif(os.name == "nt", reason="needs a POSIX shell")
def test_output_that_is_not_utf8_is_read(tmp_path: Path) -> None:
    fake = tmp_path / "docker"
    fake.write_text(f"#!/bin/sh\nprintf '{STAMP} \\377\\376\\n'\n")
    fake.chmod(0o755)
    tasks = DockerTasks("busybox", "logs", PROTECTED, binary=str(fake))
    assert tasks.logs_kept(OLD) is False
    assert tasks._first_line(OLD).startswith(STAMP)


@pytest.mark.skipif(os.name == "nt", reason="needs a POSIX shell")
def test_a_stalled_log_read_ends(tmp_path: Path) -> None:
    fake = tmp_path / "docker"
    fake.write_text("#!/bin/sh\nexec sleep 30\n")
    fake.chmod(0o755)
    with pytest.raises(TaskLookupError, match="in time"):
        DockerTasks("busybox", "logs", PROTECTED, binary=str(fake), timeout_s=0.3)._first_line(OLD)


def test_an_unknown_state_keeps_every_copy_and_the_rest_of_the_plan(tmp_path: Path) -> None:
    tasks = FakeTasks([copy(OLD, age_h=5, stopped_h=2), copy(NEW, age_h=2)])
    settings, ports = wire(tmp_path, tasks)
    plan = Planner(settings, ports).build()

    def fail() -> list[TaskContainer]:
        raise TaskLookupError("docker ps failed")

    tasks.containers = fail
    assert "docker ps failed" in {s.path: s.reason for s in Planner(settings, ports).build().skipped}["docker:stopped-tasks"]
    manifest = Applier(settings, ports, FakeLedger(), FakePublisher()).apply(plan, "r", 1)
    assert tasks.removed == [] and any(e.outcome is Outcome.FAILED for e in manifest.entries)


def test_a_copy_kept_by_name_stays(tmp_path: Path) -> None:
    tasks = FakeTasks([copy(OLD, age_h=5, stopped_h=2), copy(NEW, age_h=2)])
    settings, ports = wire(tmp_path, tasks)
    held = settings.model_copy(update={"stopped_task_keep": ["web.*"]})
    assert [c for c in Planner(held, ports).build().candidates if c.action == "docker_container_remove"] == []


def test_a_container_record_is_read_and_a_strange_one_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    state = {"Status": "exited", "ExitCode": 137, "StartedAt": STAMP, "FinishedAt": STAMP}
    labels = {"com.docker.swarm.service.id": "svc", "com.docker.swarm.task.id": "t1"}
    row = {"id": OLD, "name": "/web.1.t1", "created": STAMP, "state": state, "labels": labels}
    monkeypatch.setattr(subprocess, "run", Cli({"ps": (0, OLD, ""), "inspect": (0, json.dumps(row), "")}))
    (task,) = DockerTasks("busybox", "logs", PROTECTED).containers()
    assert (task.slot, task.stopped, task.exit_code, task.health) == ("web.1", True, 137, None)
    monkeypatch.setattr(subprocess, "run", Cli({"ps": (0, OLD, ""), "inspect": (0, "{}", "")}))
    with pytest.raises(TaskLookupError):
        DockerTasks("busybox", "logs", PROTECTED).containers()
    monkeypatch.setattr(subprocess, "run", Cli({"ps": (0, OLD, ""), "inspect": (1, "", "Error: No such object: a")}))
    assert DockerTasks("busybox", "logs", PROTECTED).containers() == []


def test_removal_uses_no_force_and_no_volume_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    cli = Cli({"rm": (0, OLD, ""), "inspect": (1, "", "no such container")})
    monkeypatch.setattr(subprocess, "run", cli)
    assert DockerTasks("busybox", "logs", PROTECTED).remove(OLD) is True
    assert cli.calls[0] == ["rm", OLD]
    with pytest.raises(TaskLookupError):
        DockerTasks("busybox", "logs", PROTECTED).remove("abc")
