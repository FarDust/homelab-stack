from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from pydantic import SecretStr

from pterodactyl_backup_retention.adapters.gcs import GcloudStore
from pterodactyl_backup_retention.adapters.metrics import TextfileMetrics
from pterodactyl_backup_retention.adapters.panel import PanelClient
from pterodactyl_backup_retention.adapters.trust_agent import ATTEMPTS, fetch_client_key
from pterodactyl_backup_retention.domain import RetentionError


def document(name: str, **extra: str) -> dict[str, str]:
    return {
        "name": name,
        "size": "7",
        "crc32c": "abc=",
        "generation": "42",
        "timeCreated": "2026-12-20T07:31:40.601000+00:00",
        "etag": "ignored",
        **extra,
    }


class Gcloud:
    def __init__(self, *outputs: object, code: int = 0) -> None:
        self.outputs = list(outputs)
        self.code = code
        self.commands: list[list[str]] = []

    def __call__(self, command: list[str]) -> subprocess.CompletedProcess[str]:
        self.commands.append(command)
        output = self.outputs.pop(0) if self.outputs else ""
        text = output if isinstance(output, str) else json.dumps(output)
        return subprocess.CompletedProcess(command, self.code, text, "boom")


def store(gcloud: Gcloud) -> GcloudStore:
    return GcloudStore("bucket", "server", "archive", run=gcloud)


def test_listing_marks_deleted_versions() -> None:
    gcloud = Gcloud([document("server/x.tar.gz"), document("server/y.tar.gz", timeDeleted="2026-12-23T18:24:06Z")])
    items = store(gcloud).list_source()
    assert [(i.uuid, i.size_bytes, i.live) for i in items] == [("x", 7, True), ("y", 7, False)]
    assert gcloud.commands[0][1:] == ["storage", "objects", "list", "gs://bucket/server/*.tar.gz", "--format=json"]


def test_listing_of_a_later_sdk_is_understood() -> None:
    raw = document("server/x.tar.gz", crc32c_hash="abc=", creation_time="2026-12-20T07:31:40+0000")
    item = {k: v for k, v in raw.items() if k not in ("crc32c", "timeCreated")}
    [live, old] = store(Gcloud([item, {**item, "noncurrent_time": "2026-12-23T18:24:06+0000"}])).list_source()
    assert (live.crc32c, live.live, old.live) == ("abc=", True, False)


def test_archive_copies_the_exact_version_and_never_overwrites() -> None:
    gcloud = Gcloud([document("server/x.tar.gz")], "", [document("archive/server/x.tar.gz")])
    adapter = store(gcloud)
    [item] = adapter.list_source()
    assert adapter.archive(item).same_content(item)
    assert gcloud.commands[1][1:] == [
        "storage", "cp", "--no-clobber", "gs://bucket/server/x.tar.gz#42", "gs://bucket/archive/server/x.tar.gz",
    ]  # fmt: skip


def test_missing_copy_after_archive_is_a_failure() -> None:
    adapter = store(Gcloud([document("server/x.tar.gz")], "", []))
    [item] = adapter.list_source()
    with pytest.raises(RetentionError, match="not readable after the copy"):
        adapter.archive(item)


@pytest.mark.parametrize("output", ["not json", [{"name": "server/x.tar.gz", "size": "7"}]])
def test_malformed_listing_is_a_failure(output: object) -> None:
    with pytest.raises(RetentionError, match="unexpected document"):
        store(Gcloud(output)).list_source()


def test_gcloud_error_is_a_failure() -> None:
    with pytest.raises(RetentionError, match="boom"):
        store(Gcloud("", code=1)).list_archive()


def test_hung_gcloud_is_a_failure() -> None:
    def hang(command: list[str]) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(command, 1)

    with pytest.raises(RetentionError, match="TimeoutExpired"):
        GcloudStore("bucket", "server", "archive", run=hang).list_source()


def panel(answer: httpx.Response | Exception) -> PanelClient:
    def handler(request: httpx.Request) -> httpx.Response:
        if isinstance(answer, Exception):
            raise answer
        return answer

    return PanelClient("https://panel", "id", SecretStr("k"), transport=httpx.MockTransport(handler))


@pytest.mark.parametrize("code", [204, 404])
def test_deleted_or_already_gone_record_is_accepted(code: int) -> None:
    panel(httpx.Response(code)).delete_backup("x")


@pytest.mark.parametrize("answer", [httpx.Response(500), httpx.ConnectError("down")])
def test_panel_failure_is_reported(answer: httpx.Response | Exception) -> None:
    with pytest.raises(RetentionError, match="panel"):
        panel(answer).delete_backup("x")


def fetch(tmp_path: Path, answers: list[httpx.Response], waits: list[float]) -> str:
    secret = tmp_path / "secret"
    secret.write_text("s\n")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"access_token": "t"}) if request.method == "POST" else answers.pop(0)

    return fetch_client_key(
        token_url="https://idp/token",
        client_id="c",
        client_secret_file=secret,
        trust_agent_url="https://trust/",
        transport=httpx.MockTransport(handler),
        sleep=waits.append,
    ).get_secret_value()


def test_short_custody_outage_is_retried(tmp_path: Path) -> None:
    waits: list[float] = []
    assert fetch(tmp_path, [httpx.Response(502), httpx.Response(200, json={"key": "k"})], waits) == "k"
    assert len(waits) == 1


def test_long_custody_outage_fails_after_bounded_attempts(tmp_path: Path) -> None:
    waits: list[float] = []
    with pytest.raises(RetentionError, match=r"HTTP 502 after 5 attempts.*secret store is sealed"):
        fetch(tmp_path, [httpx.Response(502) for _ in range(ATTEMPTS)], waits)
    assert len(waits) == ATTEMPTS - 1 and sum(waits) <= 120


@pytest.mark.parametrize(
    ("answer", "message"),
    [
        (httpx.Response(403), "HTTP 403"),
        (httpx.Response(200, json={}), "lacks the key"),
        (httpx.Response(200, json={"key": ""}), "empty key"),
    ],
)
def test_permanent_refusal_is_not_retried(tmp_path: Path, answer: httpx.Response, message: str) -> None:
    waits: list[float] = []
    with pytest.raises(RetentionError, match=message):
        fetch(tmp_path, [answer], waits)
    assert waits == []


def test_metrics_file_reports_failure_and_pending_copies(tmp_path: Path) -> None:
    path = tmp_path / "m.prom"
    newest = datetime(2026, 12, 20, tzinfo=UTC)
    TextfileMetrics(path).publish(success=False, newest_completed=newest, remote=3, local=0, archived=1, unarchived=2)
    values = dict(line.split(" ") for line in path.read_text().splitlines() if not line.startswith("#"))
    assert float(values["pterodactyl_backup_retention_last_run_success"]) == 0
    assert float(values["pterodactyl_backup_unarchived_count"]) == 2
    assert float(values["pterodactyl_backup_newest_completed_timestamp_seconds"]) == newest.timestamp()
