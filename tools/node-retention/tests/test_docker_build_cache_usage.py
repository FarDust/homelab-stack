from __future__ import annotations

import json
import traceback

import httpx
import pytest

from node_retention.adapters.docker_cli import DockerCli
from node_retention.adapters.docker_engine import DockerEngineBuildCache
from node_retention.domain.errors import BuildCacheLookupError


def _reader(
    version: str,
    usage: object,
    *,
    minimum: str = "1.24",
    status: int = 200,
) -> tuple[DockerEngineBuildCache, list[httpx.Request]]:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/version":
            return httpx.Response(200, json={"ApiVersion": version, "MinAPIVersion": minimum})
        return httpx.Response(status, json=usage)

    def transport(path: str) -> httpx.MockTransport:
        assert path == "/run/docker.sock"
        return httpx.MockTransport(handler)

    return DockerEngineBuildCache(transport), requests


def test_engine_uses_only_build_cache_summary() -> None:
    reader, requests = _reader("1.56", {"BuildCacheUsage": {"Reclaimable": 12345678, "TotalSize": 99999999}})
    assert reader.read("unix:///run/docker.sock", 10, None) == 12345678
    assert [(req.method, req.url.path, dict(req.url.params)) for req in requests] == [
        ("GET", "/version", {}),
        ("GET", "/v1.56/system/df", {"type": "build-cache"}),
    ]


def test_legacy_engine_matches_cli_unshared_unused_sum() -> None:
    reader, requests = _reader(
        "1.51",
        {
            "BuildCache": [
                {"Size": 123, "Shared": False, "InUse": False},
                {"Size": 4, "Shared": False, "InUse": False},
                {"Size": 900, "Shared": False, "InUse": True},
                {"Size": 800, "Shared": True, "InUse": False},
                {"Size": 700, "Shared": True, "InUse": True},
            ]
        },
    )
    assert reader.read("unix:///run/docker.sock", 10, None) == 127
    assert requests[-1].url.path == "/v1.51/system/df"
    assert dict(requests[-1].url.params) == {"type": "build-cache"}


@pytest.mark.parametrize("rows", [None, []])
def test_legacy_empty_cache_is_zero(rows: object) -> None:
    reader, _ = _reader("1.42", {"BuildCache": rows})
    assert reader.read("unix:///run/docker.sock", 10, None) == 0


def test_explicit_api_override_retains_filter() -> None:
    reader, requests = _reader("1.56", {"BuildCache": []})
    assert reader.read("unix:///run/docker.sock", 10, "1.43") == 0
    assert requests[-1].url.path == "/v1.43/system/df"


@pytest.mark.parametrize(
    ("version", "requested", "minimum"),
    [
        ("1.41", None, "1.24"),
        ("1.56", "1.41", "1.24"),
        ("1.56", "1.57", "1.24"),
        ("1.56", "1.42", "1.43"),
        ("1.60", None, "1.57"),
        ("invalid", None, "1.24"),
    ],
)
def test_unsupported_api_fails_before_any_df(version: str, requested: str | None, minimum: str) -> None:
    reader, requests = _reader(version, {}, minimum=minimum)
    with pytest.raises(BuildCacheLookupError):
        reader.read("unix:///run/docker.sock", 10, requested)
    assert [req.url.path for req in requests] == ["/version"]


@pytest.mark.parametrize(
    ("version", "usage"),
    [
        ("1.56", {}),
        ("1.56", {"BuildCacheUsage": {"Reclaimable": True}}),
        ("1.56", {"BuildCacheUsage": {"Reclaimable": -1}}),
        ("1.56", {"BuildCacheUsage": {"Reclaimable": "123"}}),
        ("1.56", {"BuildCacheUsage": None}),
        ("1.51", {}),
        ("1.51", {"BuildCache": [{"Size": 123, "InUse": False}]}),
        ("1.51", {"BuildCache": [{"Size": 123, "InUse": False, "Shared": "false"}]}),
    ],
)
def test_malformed_usage_is_explicit_error_without_broad_fallback(version: str, usage: object) -> None:
    reader, requests = _reader(version, usage)
    with pytest.raises(BuildCacheLookupError, match="scoped Docker build-cache usage query failed"):
        reader.read("unix:///run/docker.sock", 10, None)
    assert len(requests) == 2
    assert dict(requests[-1].url.params) == {"type": "build-cache"}


@pytest.mark.parametrize("status", [301, 400, 404, 500])
def test_failed_engine_response_never_falls_back_to_all_inventory(status: int) -> None:
    reader, requests = _reader("1.56", {}, status=status)
    with pytest.raises(BuildCacheLookupError):
        reader.read("unix:///run/docker.sock", 10, None)
    assert len(requests) == 2


def test_engine_connection_error_is_typed() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("unavailable", request=request)

    reader = DockerEngineBuildCache(lambda _: httpx.MockTransport(handler))
    with pytest.raises(BuildCacheLookupError, match="ConnectError"):
        reader.read("unix:///run/docker.sock", 10, None)


def test_malformed_response_value_does_not_escape_diagnostic() -> None:
    sentinel = "private-response-value"
    reader, _ = _reader("1.56", {"BuildCacheUsage": {"Reclaimable": sentinel}})
    with pytest.raises(BuildCacheLookupError) as failure:
        reader.read("unix:///run/docker.sock", 10, None)
    assert sentinel not in "".join(traceback.format_exception(failure.value))


def test_remote_endpoint_is_explicitly_unsupported() -> None:
    reader, requests = _reader("1.56", {})
    with pytest.raises(BuildCacheLookupError, match="Unix socket"):
        reader.read("tcp://other:2375", 10, None)
    assert requests == []


@pytest.mark.parametrize(
    ("context", "host", "commands", "endpoint"),
    [
        (None, "unix:///run/rootless.sock", [], "unix:///run/rootless.sock"),
        (None, None, ["context"], "unix:///run/selected.sock"),
        ("override", "unix:///run/ignored.sock", ["context"], "unix:///run/selected.sock"),
    ],
)
def test_cli_production_path_passes_its_selected_daemon_to_reader(
    monkeypatch: pytest.MonkeyPatch,
    context: str | None,
    host: str | None,
    commands: list[str],
    endpoint: str,
) -> None:
    for name, value in [("DOCKER_CONTEXT", context), ("DOCKER_HOST", host)]:
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    monkeypatch.setenv("DOCKER_API_VERSION", "1.52")
    cli_calls: list[str] = []

    def cli_run(self: DockerCli, *args: str) -> str:
        assert args == ("context", "inspect", "--format", "{{json .Endpoints.docker.Host}}")
        cli_calls.append(args[0])
        return json.dumps("unix:///run/selected.sock")

    def reader(chosen_endpoint: str, timeout: float, version: str | None) -> int:
        assert (chosen_endpoint, timeout, version) == (endpoint, 30, "1.52")
        return 55

    monkeypatch.setattr(DockerCli, "_run", cli_run)
    assert DockerCli("helper", timeout_s=30, build_cache_reader=reader).build_cache_reclaimable() == 55
    assert cli_calls == commands


def test_cli_context_failure_never_queries_another_daemon(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.setattr(DockerCli, "_run", lambda self, *args: "not JSON")

    def forbidden_reader(endpoint: str, timeout: float, version: str | None) -> int:
        pytest.fail("reader called after context lookup failed")

    with pytest.raises(BuildCacheLookupError, match="context lookup failed"):
        DockerCli("helper", build_cache_reader=forbidden_reader).build_cache_reclaimable()


@pytest.mark.parametrize("summary", [{}, {"TotalCount": 3, "TotalSize": 5}])
def test_a_summary_without_the_figure_means_that_nothing_can_be_freed(summary: dict[str, int]) -> None:
    # Docker leaves out every field of the summary that is zero, and sends an empty summary for an empty cache.
    reader, _ = _reader("1.56", {"BuildCache": [], "BuildCacheUsage": summary})
    assert reader.read("unix:///run/docker.sock", 10, None) == 0
