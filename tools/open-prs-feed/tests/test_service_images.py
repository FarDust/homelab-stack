"""The service image feed publishes complete facts or nothing."""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

import pytest

from open_prs_feed.adapters.process import RunResult
from open_prs_feed.adapters.service_images import GcloudRegistry, SwarmServiceImages
from open_prs_feed.adapters.sinks import LocalAtomicSink
from open_prs_feed.application.publish_service_images import PublishServiceImages
from open_prs_feed.domain.errors import FeedError

D = "sha256:" + "a" * 64
SPECS = f"count 2\ns1 reg/app:2@{D} reg/app:1\ns2 redis:7\n"
LISTING = f"reg.example/p/app\t{D}\n"


class Clock:
    def now(self) -> datetime:
        return datetime(2026, 12, 29, tzinfo=UTC)


class Runner:
    def __init__(self, specs: str = SPECS, listing: str = LISTING, code: int = 0) -> None:
        self.specs, self.listing, self.code = specs, listing, code

    def run(self, argv: Sequence[str], stdin: bytes | None, timeout_s: float) -> RunResult:
        ssh = argv[0] == "ssh"
        return RunResult(self.code if ssh else 0, (self.specs if ssh else self.listing).encode(), b"boom")


def feed(tmp: Path, runner: Runner) -> PublishServiceImages:
    return PublishServiceImages(
        SwarmServiceImages(runner, ["ssh"], "manager", 5),
        GcloudRegistry(runner, ["gcloud"], 5),
        ["reg.example/p"],
        Clock(),
        LocalAtomicSink(tmp),
        "service-images.json",
    )


def test_current_and_previous_images_and_registry_digests_are_written(tmp_path: Path) -> None:
    feed(tmp_path, Runner())()
    data = json.loads((tmp_path / "service-images.json").read_text(encoding="utf-8"))
    assert data["service_refs"] == ["redis:7", "reg/app:1", f"reg/app:2@{D}"]
    assert data["registry_digests"] == [f"reg.example/p/app@{D}"]
    assert data["schema_version"] == 1 and data["generated_at"] == "2026-12-29T00:00:00+00:00"


@pytest.mark.parametrize(
    "runner",
    [
        Runner(code=1),
        Runner(specs=""),
        Runner(specs="count 0\n"),
        Runner(specs="count 3\ns1 a:1\ns2 b:1\n"),
        Runner(specs="count 1\ns1\n"),
        Runner(listing=""),
        Runner(listing="WARNING something\n"),
    ],
)
def test_a_partial_answer_keeps_the_previous_file(tmp_path: Path, runner: Runner) -> None:
    (tmp_path / "service-images.json").write_text("previous", encoding="utf-8")
    with pytest.raises(FeedError):
        feed(tmp_path, runner)()
    assert (tmp_path / "service-images.json").read_text(encoding="utf-8") == "previous"
