import pytest
import requests
from docker.errors import APIError, NotFound

from manager_admission_guard.adapters.docker_engine import DockerEngine
from manager_admission_guard.application.guard import EngineError
from manager_admission_guard.domain.policy import Caps

HOST = {"Memory": 0, "NanoCpus": 0, "CpuShares": 0, "CpuQuota": 0, "CpuPeriod": 0, "MemorySwap": 0}
INSPECT = {
    "Id": "abc",
    "Name": "/pgtest-1",
    "Config": {"Image": "postgres", "Labels": None},
    "HostConfig": HOST,
    "State": {"Running": True},
}


def conflict(status: int = 409) -> APIError:
    response = requests.Response()
    response.status_code = status
    return APIError("container is marked for removal", response=response)


class Api:
    def __init__(self, inspect=None, update_error=None, warnings=None, applied=True, stop_error=None):
        self.inspect = inspect
        self.update_error = update_error
        self.warnings = warnings
        self.applied = applied
        self.stop_error = stop_error
        self.updates = []
        self.since = None

    def events(self, *, since, decode, filters):
        self.since = since
        yield {"Type": "container", "Action": "start", "Actor": {"ID": "abc", "Attributes": {}}}

    def inspect_container(self, container):
        if self.inspect is None:
            raise NotFound("gone")
        if isinstance(self.inspect, Exception):
            raise self.inspect
        return self.inspect

    def containers(self, *, filters):
        return [
            {"Id": "s", "Labels": {"com.docker.swarm.task.id": "t"}, "Names": ["/svc"]},
            {"Id": "a", "Labels": {}, "Names": ["/a"]},
            {"Id": "b", "Labels": None, "Names": ["/b"]},
        ]

    def update_container(self, container, **kwargs):
        if self.update_error:
            raise self.update_error
        self.updates.append(kwargs)
        if self.applied and isinstance(self.inspect, dict):
            host = dict(self.inspect["HostConfig"])
            host.update(
                Memory=kwargs["mem_limit"],
                MemorySwap=kwargs["memswap_limit"],
                CpuShares=kwargs["cpu_shares"],
                CpuQuota=kwargs.get("cpu_quota", host["CpuQuota"]),
            )
            self.inspect = {**self.inspect, "HostConfig": host}
        return {"Warnings": self.warnings}

    def stop(self, container, timeout):
        if self.stop_error:
            raise self.stop_error


def test_describe_running_and_events():
    api = Api(INSPECT)
    engine = DockerEngine(api)
    assert engine.describe("abc").name == "pgtest-1"
    assert [item.name for item in engine.running()] == ["svc", "a", "b"]
    assert list(engine.started_ids(12.7)) == ["abc"] and api.since == 12


def test_describe_vanished_returns_none_and_stop_tolerates_gone():
    engine = DockerEngine(Api(stop_error=NotFound("gone")))
    assert engine.describe("abc") is None
    engine.refuse("abc")


def test_malformed_inspect_fails():
    with pytest.raises(EngineError, match="unexpected shape"):
        DockerEngine(Api({"Id": "abc"})).describe("abc")


def test_list_row_without_names_fails():
    class NoNames(Api):
        def containers(self, *, filters):
            return [{"Id": "x", "Labels": {}}]

    with pytest.raises(EngineError, match="Names"):
        DockerEngine(NoNames()).running()


def test_caps_translate_to_quota_and_no_swap_and_are_verified():
    api = Api(INSPECT)
    DockerEngine(api).apply_caps("abc", Caps(128, 1_000_000_000, 1 << 30))
    assert api.updates == [
        {"cpu_shares": 128, "mem_limit": 1 << 30, "memswap_limit": 1 << 30, "cpu_period": 100_000, "cpu_quota": 100_000}
    ]
    DockerEngine(api).apply_caps("abc", Caps(128, 0, 1 << 30))
    assert "cpu_quota" not in api.updates[1]


def test_update_warnings_fail():
    with pytest.raises(EngineError, match="warnings"):
        DockerEngine(Api(INSPECT, warnings=["swap limit not supported"])).apply_caps("abc", Caps(128, 0, 1 << 30))


def test_update_not_applied_fails_verification():
    with pytest.raises(EngineError, match="limits not applied"):
        DockerEngine(Api(INSPECT, applied=False)).apply_caps("abc", Caps(128, 0, 1 << 30))


def test_requests_timeout_becomes_engine_error():
    with pytest.raises(EngineError, match="ReadTimeout"):
        DockerEngine(Api(requests.exceptions.ReadTimeout())).describe("abc")


def test_conflict_on_a_finished_container_counts_as_gone():
    stopped = {**INSPECT, "State": {"Running": False}}
    DockerEngine(Api(stopped, update_error=conflict())).apply_caps("abc", Caps(128, 0, 1 << 30))
    DockerEngine(Api(stopped, stop_error=conflict())).refuse("abc")
    DockerEngine(Api(stopped, update_error=conflict(500))).apply_caps("abc", Caps(128, 0, 1 << 30))
    with pytest.raises(EngineError, match="update"):
        DockerEngine(Api(INSPECT, update_error=conflict())).apply_caps("abc", Caps(128, 0, 1 << 30))


def test_event_without_actor_id_fails():
    class NoId(Api):
        def events(self, *, since, decode, filters):
            yield {"id": "legacy-only", "Action": "start"}

    with pytest.raises(EngineError, match=r"Actor\.ID"):
        list(DockerEngine(NoId(INSPECT)).started_ids(0))


def test_gone_requires_state_running():
    broken = {**INSPECT, "State": {}}
    with pytest.raises(EngineError, match=r"State\.Running"):
        DockerEngine(Api(broken, update_error=conflict())).apply_caps("abc", Caps(128, 0, 1 << 30))


def test_cut_event_stream_becomes_engine_error():
    from urllib3.exceptions import ProtocolError

    class Cut(Api):
        def events(self, *, since, decode, filters):
            raise ProtocolError("connection broken")
            yield {}

    with pytest.raises(EngineError, match="event stream"):
        list(DockerEngine(Cut(INSPECT)).started_ids(0))
