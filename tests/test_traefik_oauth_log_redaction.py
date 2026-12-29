"""Static contract for the collector security boundary and its shared regex."""

import json
import os
import re
import subprocess
import time
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).parents[1]
CONFIG = ROOT / "stacks/main/configs/logging/otel-collector.yml"
PROCESSOR = "transform/traefik_oauth_query"


def _config() -> dict:
    return yaml.safe_load(CONFIG.read_text(encoding="utf-8"))


def _statements() -> list[str]:
    return _config()["processors"][PROCESSOR]["log_statements"][0]["statements"]


def _url_regex() -> re.Pattern[str]:
    statement = _statements()[0]
    match = re.search(r'replace_pattern\(body, ("(?:\\.|[^"\\])+")', statement)
    assert match is not None
    return re.compile(json.loads(match[1]))


def test_redaction_precedes_persistent_queue_and_preserves_metrics_pipeline() -> None:
    config = _config()
    pipelines = config["service"]["pipelines"]
    assert pipelines["logs"]["processors"] == ["memory_limiter", PROCESSOR, "batch"]
    assert pipelines["logs"]["exporters"] == ["otlphttp/loki"]
    assert config["exporters"]["otlphttp/loki"]["sending_queue"]["storage"] == "redis_storage"
    assert PROCESSOR not in pipelines["metrics/gpu_idle_lab"]["processors"]
    assert config["processors"][PROCESSOR]["error_mode"] == "propagate"


def test_callback_query_redaction_retains_path_status_and_duration() -> None:
    pattern = _url_regex()
    body = '"GET /callback?scope=openid&state=synthetic-state&session_state=synthetic-session&code=synthetic%2Fcode HTTP/2" 200 1000 8ms'
    assert pattern.sub("?[REDACTED]", body) == '"GET /callback?[REDACTED] HTTP/2" 200 1000 8ms'
    referer = '"https://example.invalid/return?CODE=synthetic&other=1"'
    assert pattern.sub("?[REDACTED]", referer) == '"https://example.invalid/return?[REDACTED]"'
    assert pattern.sub("?[REDACTED]", "/callback?access_token=synthetic#section") == "/callback?[REDACTED]#section"


def test_encoded_names_and_ordinary_queries_are_path_only() -> None:
    pattern = _url_regex()
    assert pattern.sub("?[REDACTED]", "/health") == "/health"
    assert pattern.sub("?[REDACTED]", "/search?term=weather&page=2") == "/search?[REDACTED]"
    assert pattern.sub("?[REDACTED]", "/callback?%63ode=synthetic&%73tate=synthetic") == "/callback?[REDACTED]"


def test_all_url_fields_use_same_guard_and_only_traefik_records() -> None:
    statements = _statements()
    assert len(statements) == 7
    assert all('resource.attributes["service.name"] == "traefik"' in statement for statement in statements)
    assert all("IsString(" in statement for statement in statements)
    quoted_regex = re.search(r'replace_pattern\(body, ("(?:\\.|[^"\\])+")', statements[0])
    assert quoted_regex is not None
    for statement in statements[1:6]:
        assert quoted_regex[1] in statement
    assert 'set(attributes["url.query"], "[REDACTED]")' in statements[-1]
    assert 'attributes["RequestMethod"]' in statements[0]
    assert any('attributes["request_Referer"]' in statement for statement in statements)


def _otlp_attribute(key: str, value: str | int) -> dict:
    kind = "stringValue" if isinstance(value, str) else "intValue"
    return {"key": key, "value": {kind: value if isinstance(value, str) else str(value)}}


def _otlp_record(body: str, attributes: dict[str, str | int]) -> dict:
    return {"body": {"stringValue": body}, "attributes": [_otlp_attribute(k, v) for k, v in attributes.items()]}


def _resource_logs(service_name: str, records: list[dict]) -> dict:
    return {"resource": {"attributes": [_otlp_attribute("service.name", service_name)]}, "scopeLogs": [{"logRecords": records}]}


def test_native_collector_config_and_synthetic_otlp(tmp_path: Path) -> None:
    binary = os.getenv("OTELCOL_CONTRIB_BIN")
    if not binary:
        pytest.skip("Set OTELCOL_CONTRIB_BIN to run the native Collector integration gate")
    assert Path(binary).is_file()
    env = os.environ | {
        "OTEL_COLLECTOR_REDIS_ENDPOINT": "localhost:6379",
        "OTEL_COLLECTOR_REDIS_DB": "2",
        "OTEL_COLLECTOR_REDIS_SERVER_NAME": "localhost",
        "OTEL_COLLECTOR_LOKI_ENDPOINT": "http://127.0.0.1:3100/otlp",
        "REDIS_PASSWORD": "synthetic-test-value",
    }
    subprocess.run([binary, "validate", f"--config={CONFIG}"], env=env, check=True, capture_output=True, timeout=20)
    incoming, outgoing = tmp_path / "incoming.jsonl", tmp_path / "outgoing.jsonl"
    callback = "/callback?%63ode=synthetic-code&%73tate=synthetic-state&session_state=synthetic-session"
    attributes = {"RequestMethod": "GET", "RequestPath": callback, "request_Referer": f"https://example.invalid{callback}", "url.query": callback.partition("?")[2], "DownstreamStatus": 200, "Duration": 10}
    records = [
        _otlp_record(f'"GET {callback} HTTP/2" 200 8ms', attributes),
        _otlp_record('"GET /search?term=weather HTTP/2" 200 9ms', {"RequestMethod": "GET", "RequestPath": "/search?term=weather"}),
        _otlp_record("diagnostic query?unchanged", {"severity": "info"}),
    ]
    payload = {"resourceLogs": [_resource_logs("traefik", records), _resource_logs("other", [_otlp_record(f'"GET {callback} HTTP/2"', attributes)])]}
    incoming.write_text(json.dumps(payload) + "\n", encoding="utf-8")
    config = {
        "receivers": {"otlpjsonfile": {"include": [str(incoming)], "start_at": "beginning"}},
        "processors": {PROCESSOR: _config()["processors"][PROCESSOR]},
        "exporters": {"file": {"path": str(outgoing)}},
        "service": {"telemetry": {"metrics": {"level": "none"}}, "pipelines": {"logs": {"receivers": ["otlpjsonfile"], "processors": [PROCESSOR], "exporters": ["file"]}}},
    }
    test_config = tmp_path / "collector.yml"
    test_config.write_text(yaml.safe_dump(config), encoding="utf-8")
    subprocess.run([binary, "validate", f"--config={test_config}"], check=True, capture_output=True, timeout=20)
    proc = subprocess.Popen([binary, f"--config={test_config}"], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and (not outgoing.exists() or not outgoing.stat().st_size) and proc.poll() is None:
            time.sleep(0.1)
        if not outgoing.exists() or not outgoing.stat().st_size:
            raise AssertionError("native Collector did not export the synthetic OTLP record")
    finally:
        if proc.poll() is None:
            proc.terminate()
        try:
            proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate(timeout=5)
    groups = {}
    for line in outgoing.read_text(encoding="utf-8").splitlines():
        for group in json.loads(line)["resourceLogs"]:
            service = next(a["value"]["stringValue"] for a in group["resource"]["attributes"] if a["key"] == "service.name")
            groups.setdefault(service, []).extend(record for scope in group["scopeLogs"] for record in scope["logRecords"])
    assert set(groups) == {"traefik", "other"}
    assert len(groups["traefik"]) == 3
    body, fields = groups["traefik"][0]["body"]["stringValue"], {a["key"]: next(iter(a["value"].values())) for a in groups["traefik"][0]["attributes"]}
    assert body == '"GET /callback?[REDACTED] HTTP/2" 200 8ms'
    assert fields["RequestPath"] == "/callback?[REDACTED]"
    assert fields["request_Referer"] == "https://example.invalid/callback?[REDACTED]"
    assert fields["url.query"] == "[REDACTED]"
    assert fields["DownstreamStatus"] == "200" and fields["Duration"] == "10"
    assert groups["traefik"][1]["body"]["stringValue"] == '"GET /search?[REDACTED] HTTP/2" 200 9ms'
    assert groups["traefik"][2]["body"]["stringValue"] == "diagnostic query?unchanged"
    assert groups["other"][0]["body"]["stringValue"] == f'"GET {callback} HTTP/2"'
