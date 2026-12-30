"""Concurrent root disappearance is idempotent, while uncertain removals still fail."""

import errno
import os
from pathlib import Path

import pytest

from node_retention.adapters.local import LocalFileSystem
from node_retention.application.applying import Applier
from node_retention.application.planning import Planner, Ports
from node_retention.domain.errors import IncompleteTreeError, PartialPruneError
from node_retention.domain.models import Outcome
from tests.fakes import (
    GIB,
    HOUR,
    PROTECTED,
    FakeClock,
    FakeContents,
    FakeCustody,
    FakeDocker,
    FakeEvidence,
    FakeFs,
    FakeJobs,
    FakeLedger,
    FakeProcs,
    FakePublisher,
    make_settings,
)


@pytest.mark.parametrize("stage", [1, 2])
@pytest.mark.parametrize("interleaving", [
    "removed", "replaced", "symlink", "permission", "descendant", "probe-permission",
    "permission-absent", "descendant-absent",
])
def test_root_absence_revalidated_with_real_lstat(tmp_path: Path, stage: int, interleaving: str):
    root = tmp_path / "jobs"
    root.mkdir()
    candidate = root / "finished"
    candidate.mkdir()
    replacement = root / "replacement"
    replacement.mkdir()
    original_inode = candidate.stat().st_ino
    replacement_inode = replacement.stat().st_ino
    settings = make_settings(tmp_path, shm_jobs_root=root, shm_stray_root=None)
    fs = FakeFs(root_free=20 * GIB)
    fs.filesystems[str(root)] = "tmpfs"
    fs.add(str(candidate), 100, 26 * HOUR)
    ledger = FakeLedger()
    ports = Ports(fs=fs, procs=FakeProcs(), docker=FakeDocker(), clock=FakeClock(),
                  jobs=FakeJobs(ledger), evidence=FakeEvidence(), contents=FakeContents(), custody=FakeCustody())
    plan = Planner(settings, ports).build_shm()
    assert [c.path for c in plan.candidates] == [str(candidate)]
    calls = 0

    def concurrent_change(path: str):
        nonlocal calls
        calls += 1
        if calls != stage:
            return
        cause_path = path
        if interleaving in {"removed", "replaced", "symlink", "probe-permission", "permission-absent", "descendant-absent"}:
            candidate.rmdir()
        if interleaving == "replaced":
            replacement.rename(candidate)
        elif interleaving == "symlink":
            candidate.symlink_to(root / "missing-target", target_is_directory=True)
        elif interleaving in {"descendant", "descendant-absent"}:
            cause_path = str(candidate / "missing-child")
        cause = (PermissionError(errno.EACCES, "denied", path) if interleaving in {"permission", "permission-absent"}
                 else FileNotFoundError(errno.ENOENT, "gone", cause_path))
        raise IncompleteTreeError("injected read interleaving") from cause

    original_device = fs.device

    def strict_device(path: str):
        if path != str(candidate):
            return original_device(path)
        if interleaving == "probe-permission":
            raise PermissionError(errno.EACCES, "cannot prove absence", path)
        return LocalFileSystem(PROTECTED).device(path)

    fs.on_stats = concurrent_change
    fs.device = strict_device
    manifest = Applier(settings, ports, ledger, FakePublisher()).apply(plan, "race", 99)
    entry, = manifest.entries
    assert entry.outcome is (Outcome.SKIPPED_MISSING if interleaving == "removed" else Outcome.FAILED)
    assert entry.freed_bytes == 0
    assert not fs.removed
    if interleaving == "replaced":
        assert candidate.stat().st_ino == replacement_inode != original_inode
    if interleaving == "symlink":
        assert os.path.islink(candidate)


def test_partial_prune_failure_is_not_reclassified_as_missing(tmp_path: Path):
    settings = make_settings(tmp_path)
    fs = FakeFs(root_free=20 * GIB)
    path = "/dev/shm/agent-jobs/finished"
    fs.add(path, 100, 26 * HOUR)
    ledger = FakeLedger()
    ports = Ports(fs=fs, procs=FakeProcs(), docker=FakeDocker(), clock=FakeClock(),
                  jobs=FakeJobs(ledger), evidence=FakeEvidence(), contents=FakeContents(), custody=FakeCustody())
    plan = Planner(settings, ports).build_shm()

    def partial_remove(path: str):
        del fs.nodes[path]
        raise PartialPruneError(path, 40, ["7061796c6f6164"]) from FileNotFoundError(errno.ENOENT, "gone", path)

    fs.remove = partial_remove
    result = Applier(settings, ports, ledger, FakePublisher()).apply(plan, "partial", 99)
    assert result.entries[0].outcome is Outcome.FAILED
    assert result.entries[0].freed_bytes == 40
    assert result.entries[0].removed_path_bytes_hex == ["7061796c6f6164"]
