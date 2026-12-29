"""Untagged images go 24 h after the node stored them (docs/adr/node_disk_retention_adr.md, 0.21.1)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from node_retention.adapters.docker_images import stored_at
from node_retention.application.planning import Planner, Ports
from tests.fakes import (
    GIB,
    HOUR,
    NOW,
    FakeClock,
    FakeDocker,
    FakeFs,
    FakeJobs,
    FakeLedger,
    FakeProcs,
    make_settings,
)

IMAGE = "sha256:" + "a" * 64


@pytest.mark.parametrize(("placed", "goes"), [(NOW - 2 * HOUR, False), (NOW - 25 * HOUR, True), (None, False)])
def test_only_an_image_stored_a_day_ago_goes(tmp_path: Path, placed: float | None, goes: bool) -> None:
    docker = FakeDocker()
    docker.dangling_inventory[IMAGE] = GIB
    docker.dangling_placed[IMAGE] = placed
    ports = Ports(
        fs=FakeFs(root_free=20 * GIB), procs=FakeProcs(), docker=docker, clock=FakeClock(), jobs=FakeJobs(FakeLedger())
    )
    plan = Planner(make_settings(tmp_path), ports).build()
    assert ([c.image_id for c in plan.candidates] == [IMAGE]) is goes
    assert any("untagged image stored" in s.reason for s in plan.skipped) is not goes


def test_the_stored_time_is_read_from_the_image_config(tmp_path: Path) -> None:
    folder = tmp_path / "image/overlay2/imagedb/content/sha256"
    folder.mkdir(parents=True)
    (folder / ("a" * 64)).write_text("{}", encoding="utf-8")
    os.utime(folder / ("a" * 64), (5, 1000))
    assert stored_at(str(tmp_path), IMAGE) == 1000
    assert stored_at(str(tmp_path), "sha256:" + "b" * 64) is None
