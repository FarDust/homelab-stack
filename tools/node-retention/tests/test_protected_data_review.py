"""The list fails visibly when it is incomplete, and the real adapters keep what it names."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from node_retention import cli
from node_retention.adapters.build_outputs import LocalBuildOutputs
from node_retention.adapters.docker_tasks import DockerTasks
from node_retention.adapters.git_custody import _without_secrets
from node_retention.adapters.local import LocalFileSystem
from node_retention.adapters.tree_contents import GzipTreeContents
from node_retention.application.metrics import RUN_FILE, SHM_ATTEMPT_FILE
from node_retention.application.tree_owner import owners_and_jobs
from node_retention.domain.errors import ProtectedDataListError
from node_retention.protected_data_file import read_protected_data
from tests.fakes import LIST_FILE, PROTECTED, FakeFs, make_settings

RAW = json.loads(LIST_FILE.read_text(encoding="utf-8"))


def _write(tmp_path: Path, **change: object) -> Path:
    path = tmp_path / "list.json"
    path.write_text(json.dumps(RAW | change), encoding="utf-8")
    return path


@pytest.mark.parametrize(
    ("line", "kept"),
    [
        ("A /root/.ollama/models/blobs/sha256-0a1b", True),
        ("A /data/hub/models--org--name/blobs/0a1b2c", True),
        ("A /data/hub/models--org--name", True),
        ("A /srv/world/level.dat", True),
        ("A /srv/app/blobs/sha256-0a1b", False),
        ("D /root/.ollama/models/blobs/sha256-0a1b", False),
    ],
)
def test_a_stopped_container_with_a_model_in_a_listed_folder_stays(
    monkeypatch: pytest.MonkeyPatch, line: str, kept: bool
) -> None:
    tasks = DockerTasks("busybox", "logs", PROTECTED)
    answer = subprocess.CompletedProcess([], 0, f"C /root\n{line}\n", "")
    monkeypatch.setattr(tasks, "_call", lambda *args: answer)
    assert (tasks.protected_file("a" * 64) is not None) is kept


@pytest.mark.parametrize("missing", ["models", "jellyfin", "game_saves", "minecraft_worlds"])
def test_a_list_without_an_approved_group_is_refused(tmp_path: Path, missing: str) -> None:
    path = _write(tmp_path, groups=[g for g in RAW["groups"] if g["id"] != missing])
    with pytest.raises(ProtectedDataListError, match=missing):
        read_protected_data(path)


@pytest.mark.parametrize("folder", [".ollama/models/", "/.ollama/models", ".ollama//models", "./models", "a/../b"])
def test_a_folder_pattern_that_could_never_match_is_refused(tmp_path: Path, folder: str) -> None:
    models = RAW["groups"][0] | {"folders": [folder]}
    with pytest.raises(ProtectedDataListError, match="names joined by single"):
        read_protected_data(_write(tmp_path, groups=[models, *RAW["groups"][1:]]))


@pytest.mark.parametrize("root", ["//srv/media", "/srv/media/", "/srv//media", "/srv/./media", "srv/media"])
def test_a_root_that_could_never_match_is_refused(tmp_path: Path, root: str) -> None:
    groups = [g | {"roots": [root]} if g["id"] == "jellyfin" else g for g in RAW["groups"]]
    with pytest.raises(ProtectedDataListError, match="must be an absolute path"):
        read_protected_data(_write(tmp_path, groups=groups))


def _world(base: Path) -> Path:
    world = base / "world"
    for name in ("level.dat", "level.dat_old", "playerdata/a.dat", "region/r.0.0.mca", "region/c.1.1.mcc"):
        (world / name).parent.mkdir(parents=True, exist_ok=True)
        (world / name).write_text("x")
    (base / "other.txt").write_text("x")
    return world


def test_file_by_file_cleaning_leaves_a_world_whole(tmp_path: Path) -> None:
    _world(tmp_path / "cache")
    fs = LocalFileSystem(PROTECTED)
    found = fs._stale_paths(str(tmp_path / "cache"), 1e12, set())
    assert [Path(path).name for path, _ in found] == ["other.txt"]


def test_build_output_cleaning_leaves_a_world_whole(tmp_path: Path) -> None:
    world = _world(tmp_path / "build")
    found = LocalBuildOutputs(PROTECTED).partition(str(tmp_path / "build"), [])
    assert found.kept == [str(world)]
    assert found.removals == [str(tmp_path / "build" / "other.txt")]


@pytest.mark.parametrize(
    ("command", "file", "metric"),
    [
        ("apply", RUN_FILE, "node_retention_last_run_success"),
        ("guard", RUN_FILE, "node_retention_last_run_success"),
        ("shm_gc", SHM_ATTEMPT_FILE, "node_retention_shm_last_attempt_success"),
    ],
)
def test_a_list_error_is_published_as_a_failed_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, command: str, file: str, metric: str
) -> None:
    settings = make_settings(tmp_path, protected_data_file=tmp_path / "gone.json")
    published: dict[str, str] = {}
    monkeypatch.setattr(cli, "_settings", lambda: settings)
    monkeypatch.setattr(cli.TextfilePublisher, "publish", lambda self, name, text: published.update({name: text}))
    with pytest.raises(ProtectedDataListError):
        getattr(cli, command)()
    line = next(row for row in published[file].splitlines() if row.startswith(metric + "{"))
    assert line.endswith(" 0")


@pytest.mark.parametrize("empty", [False, True])
def test_every_run_names_the_list_and_says_when_it_names_no_image(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, empty: bool
) -> None:
    path = _write(tmp_path, **({"image_names": []} if empty else {}))
    cli._ports(make_settings(tmp_path, protected_data_file=path))
    shown = capsys.readouterr().err
    assert "schema 1, approved 2026-12-29T21:01:00-03:00 (card 16ba97c4), sha256 " in shown
    assert ("names no image" in shown) is empty


@pytest.mark.parametrize("url", ["https://u:/s3cret@host/r", "https://u:1/s3cret@host/r"])
def test_an_address_with_a_slash_in_the_password_is_not_shown(url: str) -> None:
    assert "s3cret" not in _without_secrets(url)


@pytest.mark.parametrize(
    ("rows", "kind"),
    [
        (("/ - ext4", "/data - ext4", "/data/jobs - tmpfs"), "tmpfs"),
        (("/ - ext4", "/data/jobs - tmpfs", "/data - ext4"), None),
        (("/ - ext4", "/data/jobs - tmpfs", "/data/jobs - ext4"), "ext4"),
    ],
)
def test_a_mount_that_a_later_one_may_hide_gives_no_type(tmp_path: Path, rows: tuple[str, ...], kind: str | None) -> None:
    table = tmp_path / "mountinfo"
    lines = [f"{n} 0 0:{n} / {row.split()[0]} rw - {row.split()[2]} src rw" for n, row in enumerate(rows, 1)]
    table.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert LocalFileSystem(PROTECTED).filesystem_type("/data/jobs/x", str(table)) == kind


def test_a_fifo_as_job_record_does_not_block(tmp_path: Path) -> None:
    os.mkfifo(tmp_path / ".agent-job")
    assert LocalFileSystem(PROTECTED).read_record(str(tmp_path / ".agent-job")) is None


def test_a_link_is_recorded_without_reading_the_repositories_behind_it(tmp_path: Path) -> None:
    class Git:
        def heads(self, tree: str) -> list[object]:
            raise AssertionError("read through a link")

    (tmp_path / "target").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "target")
    record = GzipTreeContents(tmp_path / "out", Git()).record(str(tmp_path / "link"), "run")  # type: ignore[arg-type]
    assert (record.files, record.repositories) == (1, [])


def test_the_end_of_a_job_counts_although_its_row_has_no_path() -> None:
    rows: list[dict[str, object]] = [
        {"id": "a", "who": "lane", "event": "start", "workdir": "/ci/tree"},
        {"id": "b", "who": "other", "event": "end", "result": "ok"},
        {"id": "a", "who": "lane", "event": "end", "result": "ok"},
    ]
    owners, jobs = owners_and_jobs("/ci/tree", rows, FakeFs(root_free=0))
    assert owners == ["lane"]
    assert [(job.id, job.last_event, job.result) for job in jobs] == [("a", "end", "ok")]
