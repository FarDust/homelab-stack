import json

import pytest

from manager_admission_guard.domain.build_policy import (
    BuildPolicy,
    EngineRequest,
    MalformedRequest,
    decide_build,
)

POLICY = BuildPolicy(manager="fardustdev", build_node="frost-fang")


def decide(method: str, uri: str, body: dict[str, object] | None = None):
    raw = None if body is None else json.dumps(body).encode()
    return decide_build(POLICY, EngineRequest(method, uri, raw))


@pytest.mark.parametrize(
    "uri",
    [
        "/v1.56/build?t=x&dockerfile=Dockerfile",  # classic builder and docker compose build
        "/build?version=2",  # unversioned client
        "/v1.56/session",  # BuildKit client session
        "/v1.56/grpc",  # BuildKit controller (buildx docker driver)
        "/v1.56.0/build",  # the Engine router accepts any /v[0-9.]+ prefix
        "/v1.56.0/session",
        "/v1/grpc",
        "/v1.56/%62uild",  # percent-encoded path
    ],
)
def test_build_endpoints_are_refused_with_a_message_naming_the_build_node(uri):
    decision = decide("POST", uri)
    assert not decision.allow
    assert "frost-fang" in decision.message
    assert "fardustdev" in decision.message
    assert "manager_build_refusal_adr.md" in decision.message


@pytest.mark.parametrize(
    ("method", "uri", "body"),
    [
        ("POST", "/v1.56/build/prune?all=1", None),  # cleanup stays allowed
        ("POST", "/v1.56/build/cancel?id=x", None),
        ("POST", "/v1.56/images/create?fromImage=postgres&tag=17", None),  # pulls
        ("POST", "/v1.56/services/create", {"Name": "svc"}),  # Swarm deploys
        ("POST", "/v1.56/services/abc/update?version=3", {"Name": "svc"}),
        ("GET", "/v1.56/containers/json", None),
        ("GET", "/v1.56/events?since=1", None),
        ("POST", "/v1.56/containers/create?name=cluster-utils-helper", {"Image": "alpine:3.22"}),
        ("POST", "/v1.56/containers/create", {"Image": "registry.example/buildkit-exporter:1"}),
        ("POST", "/v1.56/containers/abc123/exec", {"Cmd": ["true"]}),
    ],
)
def test_other_requests_are_allowed(method, uri, body):
    assert decide(method, uri, body).allow


@pytest.mark.parametrize(
    ("uri", "body"),
    [
        ("/v1.56/containers/create?name=buildx_buildkit_builder0", {"Image": "alpine"}),
        ("/v1.56/containers/create?name=%2Fbuildx_buildkit_b0", {"Image": "alpine"}),
        ("/v1.56/containers/create?name=mine", {"Image": "moby/buildkit:buildx-stable-1"}),
        ("/v1.56/containers/create", {"Image": "docker.io/moby/buildkit@sha256:" + "a" * 64}),
        ("/v1.56/containers/create", {"Image": "mirror:5000/moby/buildkit"}),
        ("/v1.56/containers/buildx_buildkit_builder0/start", None),
        ("/v1.56/containers/buildx_buildkit_builder0/exec", {"Cmd": ["buildctl", "dial-stdio"]}),
    ],
)
def test_buildx_builder_containers_are_refused(uri, body):
    decision = decide("POST", uri, body)
    assert not decision.allow
    assert "frost-fang" in decision.message


def test_lowercase_method_is_refused_like_uppercase():
    assert not decide("post", "/v1.56/build").allow
    assert not decide("post", "/v1.56/containers/buildx_buildkit_b0/exec", {"Cmd": ["x"]}).allow


def test_exec_on_a_builder_by_id_is_left_to_the_guard():
    # The plugin does not resolve container IDs; the guard stops buildx_buildkit_* containers on start.
    assert decide("POST", "/v1.56/containers/0123456789ab/exec", {"Cmd": ["buildctl"]}).allow


def test_non_json_body_outside_container_create_is_not_parsed():
    assert decide_build(POLICY, EngineRequest("POST", "/v1.56/images/load", b"\x00tar")).allow


def test_malformed_uri_error_omits_the_query_string():
    with pytest.raises(MalformedRequest) as caught:
        decide_build(POLICY, EngineRequest("", "/v1.56/build?buildargs=secret", None))
    assert "secret" not in str(caught.value)


def test_unreadable_create_body_is_an_explicit_error():
    with pytest.raises(MalformedRequest):
        decide_build(POLICY, EngineRequest("POST", "/v1.56/containers/create", b"not json"))
    with pytest.raises(MalformedRequest):
        decide_build(POLICY, EngineRequest("POST", "/v1.56/containers/create", b"[]"))


def test_create_without_body_is_an_explicit_error():
    # The Engine forwards every JSON create body; a missing one is unreadable, never an allow.
    with pytest.raises(MalformedRequest):
        decide_build(POLICY, EngineRequest("POST", "/v1.56/containers/create?name=x", None))


def test_request_without_method_or_path_is_an_explicit_error():
    with pytest.raises(MalformedRequest):
        decide_build(POLICY, EngineRequest("", "/v1.56/build", None))
    with pytest.raises(MalformedRequest):
        decide_build(POLICY, EngineRequest("POST", "build", None))
