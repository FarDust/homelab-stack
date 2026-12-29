"""Exact planned image identities and root-floor scope are independent of image arrival races."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from node_retention import cli
from node_retention.adapters.docker_cli import DockerCli
from node_retention.application.applying import Applier
from node_retention.application.planning import Planner, Ports
from node_retention.domain.errors import ImageLookupError
from node_retention.domain.models import Outcome
from tests.fakes import (
    DAY,
    DOCKER_DEV,
    GIB,
    FakeClock,
    FakeDocker,
    FakeFs,
    FakeJobs,
    FakeLedger,
    FakeProcs,
    FakePublisher,
    make_settings,
)

PLANNED = "sha256:" + "a" * 64
ARRIVED = "sha256:" + "b" * 64
TEMP = "node-retention-staged:" + "c" * 64


def _ports(docker: FakeDocker, fs: FakeFs) -> Ports:
    return Ports(fs=fs, procs=FakeProcs(), docker=docker, clock=FakeClock(), jobs=FakeJobs(FakeLedger()))


def test_apply_never_removes_an_image_that_arrived_after_planning(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    docker = FakeDocker()
    docker.dangling_inventory[PLANNED] = 10 * GIB
    ports = _ports(docker, FakeFs(root_free=20 * GIB))
    plan = Planner(settings, ports).build()
    assert [candidate.image_id for candidate in plan.candidates] == [PLANNED]
    docker.dangling_inventory[ARRIVED] = 20 * GIB
    manifest = Applier(settings, ports, FakeLedger(), FakePublisher()).apply(plan, "run", 1)
    assert manifest.entries[0].outcome is Outcome.DELETED
    assert manifest.entries[0].candidate.image_id == PLANNED
    assert manifest.entries[0].image_removal_ref is not None
    assert manifest.entries[0].freed_bytes == 0  # Docker rm reports IDs, not attributable bytes.
    assert manifest.entries[0].observed_filesystem_delta_bytes == 0
    assert set(docker.dangling_inventory) == {ARRIVED}


def test_apply_skips_planned_image_that_has_an_owner_tag(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    docker = FakeDocker()
    docker.dangling_inventory[PLANNED] = 10 * GIB
    ports = _ports(docker, FakeFs(root_free=20 * GIB))
    plan = Planner(settings, ports).build()
    docker.images["worker:owned"] = PLANNED
    manifest = Applier(settings, ports, FakeLedger(), FakePublisher()).apply(plan, "run", 1)
    assert manifest.entries[0].outcome is Outcome.SKIPPED_RECENT
    assert docker.calls == []


def test_root_guard_does_not_scan_or_prune_a_separate_docker_volume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class NeverScanDocker(FakeDocker):
        def dangling_images(self):
            pytest.fail("root guard scanned dangling images on a separate filesystem")

        def build_cache_reclaimable(self) -> int:
            pytest.fail("root guard scanned build cache on a separate filesystem")

    settings = make_settings(tmp_path, textfile_dir=tmp_path / "tf")
    docker = NeverScanDocker(dangling=10 * GIB, cache=GIB)
    fs = FakeFs(root_free=5 * GIB)
    ports = _ports(docker, fs)
    monkeypatch.setattr(cli, "_settings", lambda: settings)
    monkeypatch.setattr(cli, "_ports", lambda _settings: ports)
    monkeypatch.setattr(cli, "TextfilePublisher", lambda *_args, **_kwargs: FakePublisher())
    monkeypatch.setattr(cli, "JsonlLedger", lambda _path: FakeLedger())
    result = CliRunner().invoke(cli.app, ["guard"])
    assert result.exit_code == cli.EXIT_FLOOR_UNMET, result.output  # it freed nothing under the floor
    assert docker.calls == []
    assert docker.dangling_inventory


def test_root_guard_docker_on_root_still_plans_exact_ids(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    docker = FakeDocker()
    docker.root_dir = "/docker-on-root"
    docker.dangling_inventory[PLANNED] = 4 * GIB
    plan = Planner(settings, _ports(docker, FakeFs(root_free=5 * GIB))).build(root_only=True)
    assert [candidate.image_id for candidate in plan.candidates] == [PLANNED]
    assert plan.root_reclaimable_bytes == 4 * GIB


def test_root_guard_rechecks_docker_device_immediately_before_each_removal(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    docker = FakeDocker(cache=GIB)
    docker.root_dir = "/docker-on-root"
    docker.dangling_inventory[PLANNED] = 4 * GIB
    ports = _ports(docker, FakeFs(root_free=5 * GIB))
    plan = Planner(settings, ports).build(root_only=True)
    assert len(plan.candidates) == 2
    docker.root_dir = "/var/lib/docker"  # now a different device
    manifest = Applier(settings, ports, FakeLedger(), FakePublisher()).apply(plan, "run", 1)
    assert manifest.root_only
    assert all(entry.outcome is Outcome.SKIPPED_UNSAFE for entry in manifest.entries)
    assert docker.calls == []
    assert docker.dangling_inventory == {PLANNED: 4 * GIB}


def test_root_guard_skips_off_root_cache_stats_and_global_budget(tmp_path: Path) -> None:
    settings = make_settings(tmp_path, cache_units=[Path("/h/offroot-cache"), Path("/h/root-cache")], cache_roots=[])
    fs = FakeFs(root_free=7 * GIB)
    fs.add("/h/offroot-cache", 20 * GIB, 7 * DAY)
    fs.devices["/h/offroot-cache"] = DOCKER_DEV
    fs.add("/h/root-cache", 2 * GIB, 7 * DAY)

    def inspect(path: str) -> None:
        assert path != "/h/offroot-cache"

    fs.on_stats = inspect
    plan = Planner(settings, _ports(FakeDocker(), fs)).build(root_only=True)
    assert plan.root_only and plan.budget_used_bytes == 2 * GIB
    assert [candidate.path for candidate in plan.candidates] == ["/h/root-cache"]


def test_manifest_declares_exact_temporary_ref_before_removal_failure(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)

    class FailedRemoval(FakeDocker):
        def remove_dangling_image(self, image_id: str, temporary_ref: str) -> bool:
            manifest = json.loads((settings.state_dir / "manifest-run.json").read_text(encoding="utf-8"))
            assert manifest["entries"][0]["image_removal_ref"] == temporary_ref
            assert manifest["entries"][0]["candidate"]["image_id"] == image_id
            raise subprocess.CalledProcessError(1, ["docker", "image", "rm", temporary_ref])

    docker = FailedRemoval()
    docker.dangling_inventory[PLANNED] = GIB
    ports = _ports(docker, FakeFs(root_free=20 * GIB))
    manifest = Applier(settings, ports, FakeLedger(), FakePublisher()).apply(Planner(settings, ports).build(), "run", 1)
    assert manifest.entries[0].outcome is Outcome.FAILED
    assert manifest.entries[0].image_removal_ref is not None
    stored = json.loads((settings.state_dir / "manifest-run.json").read_text(encoding="utf-8"))
    assert stored["entries"][0]["image_removal_ref"] == manifest.entries[0].image_removal_ref


def test_image_verification_error_records_entry_failure_before_aborting(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)

    class LostVerification(FakeDocker):
        def remove_dangling_image(self, image_id: str, temporary_ref: str) -> bool:
            self.images[temporary_ref] = image_id  # The already declared custody tag exists.
            raise ImageLookupError("temporary reference verification failed")

    docker = LostVerification()
    docker.dangling_inventory[PLANNED] = GIB
    ports = _ports(docker, FakeFs(root_free=20 * GIB))
    ledger = FakeLedger()
    with pytest.raises(ImageLookupError):
        Applier(settings, ports, ledger, FakePublisher()).apply(Planner(settings, ports).build(), "run", 1)
    manifest = json.loads((settings.state_dir / "manifest-run.json").read_text(encoding="utf-8"))
    entry = manifest["entries"][0]
    assert entry["outcome"] == "failed"
    assert entry["detail"] == "ImageLookupError: temporary reference verification failed"
    assert docker.images[entry["image_removal_ref"]] == PLANNED
    assert ledger.rows[-1]["event"] == "end" and ledger.rows[-1]["result"] == "exit=1"


class ImageDaemon:
    """Docker's remove-by-reference semantics: another tag keeps the same underlying image."""

    def __init__(
        self,
        *,
        concurrent_owner: bool = False,
        fail_remove: bool = False,
        container_ref: bool = False,
        digest_ref: bool = False,
    ) -> None:
        self.images: dict[str, set[str]] = {PLANNED: set(), ARRIVED: set()}
        self.commands: list[list[str]] = []
        self.concurrent_owner = concurrent_owner
        self.fail_remove = fail_remove
        self.container_ref = container_ref
        self.digest_ref = digest_ref

    def _lookup(self, ref: str) -> str | None:
        if ref in self.images:
            return ref
        return next((image_id for image_id, tags in self.images.items() if ref in tags), None)

    def run(self, argv: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        self.commands.append(argv)
        args = argv[1:]
        if args[0] == "info":
            return subprocess.CompletedProcess(argv, 0, stdout="/no-such-docker-root\n")
        if args[:2] == ["image", "ls"]:
            assert args[2:] == ["--filter", "dangling=true", "--no-trunc", "--quiet"]
            return subprocess.CompletedProcess(
                argv, 0, stdout="\n".join(i for i, tags in self.images.items() if not tags)
            )
        if args[:2] == ["image", "inspect"]:
            image_id = self._lookup(args[-1])
            if image_id is None:
                return subprocess.CompletedProcess(argv, 1, stdout="", stderr="No such image")
            if args[3] == "{{.Id}}":
                return subprocess.CompletedProcess(argv, 0, stdout=image_id)
            rows = [
                json.dumps(
                    {
                        "Id": inspected_id,
                        "RepoTags": sorted(self.images[inspected_id]),
                        "RepoDigests": ["worker@sha256:" + "d" * 64]
                        if self.digest_ref and inspected_id == PLANNED
                        else [],
                        "Size": 123,
                    }
                )
                for inspected_id in args[4:]
            ]
            return subprocess.CompletedProcess(argv, 0, stdout="\n".join(rows))
        if args[:2] == ["container", "ls"]:
            assert args[2:5] == ["--all", "--quiet", "--filter"] and args[5].startswith("ancestor=sha256:")
            return subprocess.CompletedProcess(
                argv, 0, stdout="container-id" if self.container_ref and args[5] == f"ancestor={PLANNED}" else ""
            )
        if args[:2] == ["image", "tag"]:
            assert args[2:] == [PLANNED, TEMP]
            self.images[PLANNED].add(TEMP)
            if self.concurrent_owner:
                self.images[PLANNED].add("worker:owned")
            return subprocess.CompletedProcess(argv, 0, stdout="")
        if args[:2] == ["image", "rm"]:
            assert args[2:] == ["--no-prune", TEMP]
            if self.fail_remove:
                raise subprocess.CalledProcessError(1, argv)
            self.images[PLANNED].remove(TEMP)
            if not self.images[PLANNED]:
                del self.images[PLANNED]
            return subprocess.CompletedProcess(argv, 0, stdout="Untagged: " + TEMP)
        pytest.fail(f"unexpected daemon operation: {args[:2]}")


@pytest.mark.parametrize("concurrent_owner", [False, True])
def test_native_cli_uses_only_a_private_reference_and_preserves_concurrent_owner(
    monkeypatch: pytest.MonkeyPatch, concurrent_owner: bool
) -> None:
    daemon = ImageDaemon(concurrent_owner=concurrent_owner)
    monkeypatch.setattr(subprocess, "run", daemon.run)
    assert DockerCli("helper").remove_dangling_image(PLANNED, TEMP) is not concurrent_owner
    assert ARRIVED in daemon.images
    if concurrent_owner:
        assert daemon.images[PLANNED] == {"worker:owned"}
    else:
        assert PLANNED not in daemon.images


def test_native_cli_failure_leaves_only_recoverable_safe_custody(monkeypatch: pytest.MonkeyPatch) -> None:
    daemon = ImageDaemon(fail_remove=True)
    monkeypatch.setattr(subprocess, "run", daemon.run)
    with pytest.raises(subprocess.CalledProcessError):
        DockerCli("helper").remove_dangling_image(PLANNED, TEMP)
    assert daemon.images[PLANNED] == {TEMP}
    assert ARRIVED in daemon.images


def test_native_cli_rejects_unsafe_references(monkeypatch: pytest.MonkeyPatch) -> None:
    daemon = ImageDaemon()
    monkeypatch.setattr(subprocess, "run", daemon.run)
    with pytest.raises(ImageLookupError):
        DockerCli("helper").remove_dangling_image(PLANNED, "worker:owned")
    assert daemon.commands == []


@pytest.mark.parametrize("ref_type", ["digest", "container"])
def test_existing_digest_or_container_reference_is_kept(monkeypatch: pytest.MonkeyPatch, ref_type: str) -> None:
    daemon = ImageDaemon(container_ref=ref_type == "container", digest_ref=ref_type == "digest")
    monkeypatch.setattr(subprocess, "run", daemon.run)
    docker = DockerCli("helper")
    found = docker.dangling_images()
    assert [(image.image_id, image.placed_at) for image in found] == [(ARRIVED, None)]
    assert not docker.remove_dangling_image(PLANNED, TEMP)
    assert PLANNED in daemon.images
    assert not any(argv[1:3] in (["image", "tag"], ["image", "rm"]) for argv in daemon.commands)


def test_preexisting_temporary_reference_is_never_overwritten(monkeypatch: pytest.MonkeyPatch) -> None:
    daemon = ImageDaemon()
    daemon.images[ARRIVED].add(TEMP)
    monkeypatch.setattr(subprocess, "run", daemon.run)
    with pytest.raises(ImageLookupError, match="temporary reference already exists"):
        DockerCli("helper").remove_dangling_image(PLANNED, TEMP)
    assert daemon.images[ARRIVED] == {TEMP}
    assert not any(argv[1:3] in (["image", "tag"], ["image", "rm"]) for argv in daemon.commands)
