"""The container mount scan when containers come and go during the scan.

Decision record: docs/adr/node_disk_retention_adr.md, section "Container mount scan races". A container removed between
`docker ps -aq` and `docker inspect` made the whole inspect exit 1, so every run failed; only that answer is tolerated.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable

import pytest

from node_retention.adapters.docker_cli import DockerCli
from node_retention.domain.errors import MountScanError


class FakeDaemon:
    """`docker ps -aq` and `docker inspect` over a container table; `on_ps` and `on_inspect` mutate it between calls."""

    def __init__(self, containers: dict[str, list[str]], no_such: str = "error: no such object: {id}") -> None:
        self.containers = containers
        self.no_such = no_such
        self.on_ps: list[Callable[[FakeDaemon], None]] = []
        self.on_inspect: list[Callable[[FakeDaemon], None]] = []
        self.stderr_override: str | None = None
        self.calls: list[list[str]] = []

    def run(self, argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        self.calls.append(argv)
        args = argv[1:]
        if args[:2] == ["ps", "-aq"]:
            out = "".join(f"{cid}\n" for cid in self.containers)
            if self.on_ps:
                self.on_ps.pop(0)(self)
            return subprocess.CompletedProcess(argv, 0, out, "")
        if args[0] == "inspect":
            if self.on_inspect:
                self.on_inspect.pop(0)(self)
            if self.stderr_override is not None:
                return subprocess.CompletedProcess(argv, 1, "", self.stderr_override)
            assert args[1:3] == ["--type", "container"], args
            ids = args[5:]
            out = "".join(f"{m}\n" for cid in ids if cid in self.containers for m in self.containers[cid])
            missing = [self.no_such.format(id=cid) for cid in ids if cid not in self.containers]
            return subprocess.CompletedProcess(
                argv, 1 if missing else 0, out, "\n".join(missing) + ("\n" if missing else "")
            )
        raise AssertionError(f"unexpected docker call {argv}")


@pytest.fixture
def daemon(monkeypatch: pytest.MonkeyPatch) -> FakeDaemon:
    fake = FakeDaemon({"aaa": ["/dev/shm/agent-jobs/a"], "bbb": ["/srv/b"], "ccc": []})
    monkeypatch.setattr(subprocess, "run", fake.run)
    return fake


def _drop(cid: str) -> Callable[[FakeDaemon], None]:
    return lambda d: d.containers.pop(cid)


def test_a_stable_set_of_containers_is_read_in_one_inspect(daemon: FakeDaemon) -> None:
    assert DockerCli("helper").mount_sources() == {"/dev/shm/agent-jobs/a", "/srv/b"}
    assert [c[1] for c in daemon.calls] == ["ps", "inspect", "ps"]


@pytest.mark.parametrize(
    "message",
    [
        "error: no such object: {id}",
        "Error: No such object: {id}",
        "Error response from daemon: No such container: {id}",
    ],
)
def test_a_container_removed_before_the_inspect_is_gone_not_a_failure(daemon: FakeDaemon, message: str) -> None:
    daemon.no_such = message
    daemon.on_ps.append(_drop("aaa"))  # removed right after the listing that named it
    assert DockerCli("helper").mount_sources() == {"/srv/b"}
    # the survivors are inspected again on their own, never trusted from the failed call
    assert [c[6:] for c in daemon.calls if c[1] == "inspect"] == [["aaa", "bbb", "ccc"], ["bbb", "ccc"]]


def test_a_container_removed_between_retries_is_also_gone(daemon: FakeDaemon) -> None:
    daemon.on_ps.append(_drop("aaa"))
    daemon.on_inspect.extend([lambda d: None, _drop("bbb")])
    assert DockerCli("helper").mount_sources() == set()


def test_a_container_created_during_the_scan_is_inspected_too(daemon: FakeDaemon) -> None:
    daemon.on_ps.append(lambda d: d.containers.update({"ddd": ["/dev/shm/agent-jobs/new"]}))
    assert "/dev/shm/agent-jobs/new" in DockerCli("helper").mount_sources()


def test_any_other_daemon_error_fails_closed(daemon: FakeDaemon) -> None:
    daemon.stderr_override = (
        "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. Is the docker daemon running?\n"
    )
    with pytest.raises(MountScanError, match="Cannot connect"):
        DockerCli("helper").mount_sources()


def test_a_missing_container_mixed_with_another_error_fails_closed(daemon: FakeDaemon) -> None:
    daemon.stderr_override = "error: no such object: aaa\npermission denied while trying to connect\n"
    with pytest.raises(MountScanError):
        DockerCli("helper").mount_sources()


def test_a_missing_id_the_scan_did_not_ask_about_fails_closed(daemon: FakeDaemon) -> None:
    daemon.stderr_override = "error: no such object: zzz\n"
    with pytest.raises(MountScanError):
        DockerCli("helper").mount_sources()


def test_a_listing_that_never_settles_fails_closed(daemon: FakeDaemon) -> None:
    counter = iter(range(100))
    daemon.on_ps.extend([lambda d: d.containers.update({f"n{next(counter)}": ["/x"]}) for _ in range(10)])
    with pytest.raises(MountScanError, match="kept appearing"):
        DockerCli("helper").mount_sources()


def test_a_timeout_fails_closed(monkeypatch: pytest.MonkeyPatch, daemon: FakeDaemon) -> None:
    def slow(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if argv[1] == "inspect":
            raise subprocess.TimeoutExpired(argv, 1)
        return daemon.run(argv, **kwargs)

    monkeypatch.setattr(subprocess, "run", slow)
    with pytest.raises(MountScanError, match="TimeoutExpired"):
        DockerCli("helper").mount_sources()


def test_an_inspect_that_fails_with_empty_stderr_fails_closed(daemon: FakeDaemon) -> None:
    daemon.stderr_override = ""
    with pytest.raises(MountScanError, match="inspect failed"):
        DockerCli("helper").mount_sources()


@pytest.mark.parametrize("failure", ["exit", "timeout", "missing-binary"])
def test_a_listing_that_fails_raises_mount_scan_error(
    monkeypatch: pytest.MonkeyPatch, daemon: FakeDaemon, failure: str
) -> None:
    def broken_ps(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if argv[1] != "ps":
            return daemon.run(argv, **kwargs)
        if failure == "timeout":
            raise subprocess.TimeoutExpired(argv, 1)
        if failure == "missing-binary":
            raise FileNotFoundError(2, "No such file or directory", argv[0])
        return subprocess.CompletedProcess(argv, 1, "", "Cannot connect to the Docker daemon\n")

    monkeypatch.setattr(subprocess, "run", broken_ps)
    with pytest.raises(MountScanError, match="docker ps"):
        DockerCli("helper").mount_sources()


def test_a_mounted_path_that_ends_in_a_space_is_kept_as_it_is(daemon: FakeDaemon) -> None:
    daemon.containers["ddd"] = ["/dev/shm/job ", "/dev/shm/a\u2028b"]
    assert {"/dev/shm/job ", "/dev/shm/a\u2028b"} <= DockerCli("helper").mount_sources()
