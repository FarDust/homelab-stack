import pytest
from docker.errors import NotFound

from manager_admission_guard.adapters.docker_engine import DockerEngine
from manager_admission_guard.application.guard import EngineError
from manager_admission_guard.domain.policy import Caps


class Api:
    def __init__(self, inspect=None):
        self.inspect = inspect
        self.updates = []

    def events(self, *, decode, filters):
        yield {"Type": "container", "Action": "start", "Actor": {"ID": "abc", "Attributes": {}}}

    def inspect_container(self, container):
        if self.inspect is None:
            raise NotFound("gone")
        return self.inspect

    def containers(self, *, filters):
        return [
            {"Labels": {"com.docker.swarm.task.id": "t"}, "Names": ["/svc"]},
            {"Labels": {}, "Names": ["/a"]},
            {"Labels": None, "Names": ["/b"]},
        ]

    def update_container(self, container, **kwargs):
        self.updates.append(kwargs)

    def stop(self, container, timeout):
        raise NotFound("gone")


INSPECT = {
    "Id": "abc",
    "Name": "/pgtest-1",
    "Config": {"Image": "postgres", "Labels": None},
    "HostConfig": {"Memory": 0, "NanoCpus": 0},
}


def test_describe_and_count():
    engine = DockerEngine(Api(INSPECT))
    assert engine.describe("abc").name == "pgtest-1"
    assert engine.running_adhoc_names() == ["a", "b"]
    assert list(engine.started_ids()) == ["abc"]


def test_describe_vanished_returns_none_and_stop_tolerates_gone():
    engine = DockerEngine(Api())
    assert engine.describe("abc") is None
    engine.refuse("abc")


def test_malformed_inspect_fails():
    with pytest.raises(EngineError, match="unexpected shape"):
        DockerEngine(Api({"Id": "abc"})).describe("abc")


def test_caps_translate_to_quota_and_no_swap():
    api = Api(INSPECT)
    DockerEngine(api).apply_caps("abc", Caps(128, 1_000_000_000, 1 << 30))
    assert api.updates == [
        {"cpu_shares": 128, "mem_limit": 1 << 30, "memswap_limit": 1 << 30, "cpu_period": 100_000, "cpu_quota": 100_000}
    ]
    DockerEngine(api).apply_caps("abc", Caps(128, 0, 1 << 30))
    assert "cpu_quota" not in api.updates[1]


def test_event_without_actor_id_fails():
    class NoId(Api):
        def events(self, *, decode, filters):
            yield {"id": "legacy-only", "Action": "start"}

    with pytest.raises(EngineError, match=r"Actor.ID"):
        list(DockerEngine(NoId(INSPECT)).started_ids())
