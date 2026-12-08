import base64
import json

from starlette.testclient import TestClient

from manager_admission_guard.adapters.authz_api import PLUGIN_CONTENT_TYPE, create_app
from manager_admission_guard.domain.build_policy import BuildPolicy

POLICY = BuildPolicy(manager="fardustdev", build_node="frost-fang")


def client():
    rows: list[dict[str, object]] = []
    return TestClient(create_app(POLICY, rows.append)), rows


def authz(test_client, method: str, uri: str, body: bytes | None = None, **extra):
    payload = {"User": "", "RequestMethod": method, "RequestURI": uri, "RequestHeader": {}, **extra}
    if body is not None:
        payload["RequestBody"] = base64.b64encode(body).decode()
    return test_client.post("/AuthZPlugin.AuthZReq", content=json.dumps(payload))


def test_activate_declares_authz():
    test_client, _ = client()
    response = test_client.post("/Plugin.Activate")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith(PLUGIN_CONTENT_TYPE)
    assert response.json() == {"Implements": ["authz"]}


def test_build_is_refused_and_recorded():
    test_client, rows = client()
    response = authz(test_client, "POST", "/v1.56/build?t=secret-tag&buildargs=%7B%7D")
    body = response.json()
    assert body["Allow"] is False
    assert "frost-fang" in body["Msg"]
    # The query string (tags, build args) stays out of the record.
    assert rows == [{"event": "refuse", "method": "POST", "uri": "/v1.56/build"}]


def test_ordinary_request_is_allowed_without_a_record():
    test_client, rows = client()
    created = json.dumps({"Image": "alpine:3.22"}).encode()
    assert authz(test_client, "POST", "/v1.56/containers/create?name=x", created).json() == {"Allow": True}
    assert authz(test_client, "GET", "/v1.56/info").json() == {"Allow": True}
    assert rows == []


def test_buildkit_container_body_is_decoded_and_refused():
    test_client, _ = client()
    created = json.dumps({"Image": "moby/buildkit:buildx-stable-1"}).encode()
    assert authz(test_client, "POST", "/v1.56/containers/create", created).json()["Allow"] is False


def test_responses_pass_unchanged():
    test_client, _ = client()
    response = test_client.post("/AuthZPlugin.AuthZRes", content=json.dumps({"RequestURI": "/v1.56/build"}))
    assert response.json() == {"Allow": True}


def test_missing_required_field_is_an_explicit_error_not_an_allow():
    test_client, rows = client()
    response = test_client.post("/AuthZPlugin.AuthZReq", content=json.dumps({"RequestMethod": "POST"}))
    body = response.json()
    assert body["Allow"] is False
    assert "could not read the request" in body["Err"]
    assert rows[0]["event"] == "error"


def test_body_that_is_not_base64_is_an_explicit_error():
    test_client, _ = client()
    response = test_client.post(
        "/AuthZPlugin.AuthZReq",
        content=json.dumps({"RequestMethod": "POST", "RequestURI": "/v1.56/containers/create", "RequestBody": "%%"}),
    )
    assert response.json()["Allow"] is False
    assert "Err" in response.json()


def test_non_ascii_body_is_a_malformed_request_not_an_unexpected_failure():
    test_client, rows = client()
    payload = {"RequestMethod": "POST", "RequestURI": "/v1.56/containers/create", "RequestBody": "é"}
    response = test_client.post("/AuthZPlugin.AuthZReq", content=json.dumps(payload))
    assert response.json()["Allow"] is False
    assert "could not read the request" in response.json()["Err"]
    assert rows[0]["error"] == "MalformedRequest"


def test_malformed_json_is_an_explicit_error():
    test_client, _ = client()
    response = test_client.post("/AuthZPlugin.AuthZReq", content=b"{")
    assert response.json()["Allow"] is False
    assert "Err" in response.json()


def test_authz_command_requires_the_systemd_socket(monkeypatch):
    from typer.testing import CliRunner

    from manager_admission_guard.cli import app

    monkeypatch.delenv("LISTEN_FDS", raising=False)
    result = CliRunner().invoke(app, ["authz"])
    assert result.exit_code == 2


def test_authz_command_refuses_a_socket_meant_for_another_process(monkeypatch):
    from typer.testing import CliRunner

    from manager_admission_guard.cli import app

    monkeypatch.setenv("LISTEN_FDS", "1")
    monkeypatch.setenv("LISTEN_PID", "1")  # systemd passed the socket to a different PID
    result = CliRunner().invoke(app, ["authz"])
    assert result.exit_code == 2


def test_unexpected_failure_is_recorded_and_denied(monkeypatch):
    from manager_admission_guard.adapters import authz_api

    def broken(*_args):
        raise RuntimeError("boom")

    monkeypatch.setattr(authz_api, "decide_build", broken)
    rows: list[dict[str, object]] = []
    test_client = TestClient(create_app(POLICY, rows.append), raise_server_exceptions=False)
    response = authz(test_client, "GET", "/v1.56/info")
    assert response.json()["Allow"] is False
    assert "RuntimeError" in response.json()["Err"]
    assert rows == [{"event": "error", "error": "RuntimeError"}]
