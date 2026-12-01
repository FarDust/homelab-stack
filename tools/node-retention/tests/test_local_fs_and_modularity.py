from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import pytest

from node_retention.adapters.local import LocalFileSystem, ProcProcesses
from node_retention.domain.errors import IncompleteProcessScanError, IncompleteTreeError, PartialPruneError
from node_retention.domain.rules import in_use

SRC = Path(__file__).resolve().parents[1] / "src"


def test_production_modules_stay_under_the_line_ceiling() -> None:
    for path in SRC.rglob("*.py"):
        assert len(path.read_text(encoding="utf-8").splitlines()) <= 1000, path


linux_only = pytest.mark.skipif(sys.platform != "linux", reason="adapter targets Linux (st_blocks, /proc)")


@linux_only
def test_stats_use_newest_file_time_and_leave_directories_alone(tmp_path: Path) -> None:
    root = tmp_path / "unit"
    (root / "sub").mkdir(parents=True)
    old, fresh = root / "old.bin", root / "sub" / "fresh.bin"
    old.write_bytes(b"x" * 4096)
    fresh.write_bytes(b"y" * 4096)
    long_ago = time.time() - 40 * 86400
    os.utime(old, (long_ago, long_ago))
    stats = LocalFileSystem().stats(str(root))
    assert stats.size_bytes >= 8192
    assert time.time() - stats.newest_ts < 60  # the fresh file decides


@linux_only
def test_remove_deletes_trees_and_symlinks_without_following(tmp_path: Path) -> None:
    target = tmp_path / "keep"
    target.mkdir()
    (target / "f").write_text("data")
    tree = tmp_path / "tree"
    (tree / "a").mkdir(parents=True)
    (tree / "link").symlink_to(target)
    LocalFileSystem().remove(str(tree))
    assert not tree.exists() and (target / "f").read_text() == "data"


@linux_only
def test_ownership_check_tolerates_entries_that_vanish(tmp_path: Path) -> None:
    assert LocalFileSystem().owned_by_current_user(str(tmp_path / "gone")) is False


@linux_only
def test_stats_count_hardlinks_once_and_ignore_symlink_and_directory_reads(tmp_path: Path) -> None:
    root = tmp_path / "unit"
    root.mkdir()
    first = root / "a.bin"
    first.write_bytes(b"z" * 8192)
    os.link(first, root / "b.bin")
    (root / "link").symlink_to(first)
    old = time.time() - 30 * 86400
    for path in (first,):
        os.utime(path, (old, old))
    stats = LocalFileSystem().stats(str(root))
    assert 8192 <= stats.size_bytes < 16384 + 8192
    assert time.time() - stats.newest_atime > 29 * 86400  # listing and symlink reads did not refresh it


@linux_only
@pytest.mark.parametrize("error", [PermissionError, FileNotFoundError])
def test_stats_refuses_incomplete_lstat(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: type[OSError]) -> None:
    root = tmp_path / "run"
    (root / "locked").mkdir(parents=True)
    (root / "ok.bin").write_bytes(b"x" * 4096)
    real = os.lstat

    def lstat(path: str, *args: object, **kw: object) -> os.stat_result:
        if str(path).endswith("locked"):
            raise error(13, "unavailable", str(path))
        return real(path, *args, **kw)

    monkeypatch.setattr(os, "lstat", lstat)
    with pytest.raises(IncompleteTreeError, match="cannot stat candidate tree entry") as failure:
        LocalFileSystem().stats(str(root))
    assert isinstance(failure.value.__cause__, error)


@linux_only
@pytest.mark.parametrize("error", [PermissionError, FileNotFoundError])
def test_stats_refuses_incomplete_scandir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: type[OSError]) -> None:
    root = tmp_path / "run"
    (root / "locked").mkdir(parents=True)
    real = os.scandir

    def scandir(path: str, *args: object, **kw: object) -> os.ScandirIterator[str]:
        if str(path).endswith("locked"):
            raise error(13, "unavailable", str(path))
        return real(path, *args, **kw)

    monkeypatch.setattr(os, "scandir", scandir)
    with pytest.raises(IncompleteTreeError, match="cannot list candidate tree directory") as failure:
        LocalFileSystem().stats(str(root))
    assert isinstance(failure.value.__cause__, error)


def test_process_scan_refuses_inaccessible_descriptors(monkeypatch: pytest.MonkeyPatch) -> None:
    def listdir(path: str) -> list[str]:
        if path == "/proc":
            return ["42"]
        raise PermissionError("descriptor namespace denied")

    monkeypatch.setattr(os, "listdir", listdir)
    monkeypatch.setattr(os, "readlink", lambda path: "/safe")
    with pytest.raises(IncompleteProcessScanError, match="cannot inspect process descriptors") as failure:
        ProcProcesses().open_paths()
    assert isinstance(failure.value.__cause__, PermissionError)


def test_process_scan_refuses_inaccessible_mapping(monkeypatch: pytest.MonkeyPatch) -> None:
    def inaccessible(*args: object, **kwargs: object) -> None:
        raise PermissionError("mapping namespace denied")

    monkeypatch.setattr("builtins.open", inaccessible)
    with pytest.raises(IncompleteProcessScanError, match="cannot inspect process mappings") as failure:
        ProcProcesses._mapped_files("/proc/42/maps")
    assert isinstance(failure.value.__cause__, PermissionError)


def test_vanished_descriptor_does_not_hide_later_open_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(os, "listdir", lambda path: ["42"] if path == "/proc" else ["1", "2"])

    def readlink(path: str) -> str:
        if path.endswith("/fd/1"):
            raise FileNotFoundError(path)
        if path.endswith("/fd/2"):
            return "/candidate/in-use"
        return "/elsewhere"

    monkeypatch.setattr(os, "readlink", readlink)
    monkeypatch.setattr(ProcProcesses, "_mapped_files", staticmethod(lambda path: set()))
    assert in_use("/candidate", ProcProcesses().open_paths())

@pytest.mark.parametrize("state,flags", [("S", 0x00200000), ("Z", 0)])
def test_process_scan_accepts_proven_linkless_process_and_checks_descriptors(
    monkeypatch: pytest.MonkeyPatch, state: str, flags: int
) -> None:
    monkeypatch.setattr(os, "listdir", lambda path: ["42"] if path == "/proc" else ["1"])
    monkeypatch.setattr(os, "stat", lambda path: object())

    def readlink(path: str) -> str:
        if path.endswith(("/cwd", "/exe")):
            raise FileNotFoundError(path)
        return "/candidate/in-use"

    monkeypatch.setattr(os, "readlink", readlink)
    monkeypatch.setattr(ProcProcesses, "_linkless_identity", staticmethod(lambda base: (state, 123)))
    monkeypatch.setattr(ProcProcesses, "_mapped_files", staticmethod(lambda path: set()))
    assert in_use("/candidate", ProcProcesses().open_paths())


def test_process_scan_refuses_missing_link_for_unidentified_live_process(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(os, "listdir", lambda path: ["42"])
    monkeypatch.setattr(os, "stat", lambda path: object())
    monkeypatch.setattr(os, "readlink", lambda path: (_ for _ in ()).throw(FileNotFoundError(path)))
    monkeypatch.setattr(ProcProcesses, "_linkless_identity", staticmethod(lambda base: None))
    with pytest.raises(IncompleteProcessScanError, match="process reference vanished"):
        ProcProcesses().open_paths()


def test_process_scan_refuses_changed_linkless_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    identities = iter([("S", 123), ("S", 123), ("S", 124)])
    monkeypatch.setattr(os, "listdir", lambda path: ["42"] if path == "/proc" else [])
    monkeypatch.setattr(os, "stat", lambda path: object())
    monkeypatch.setattr(os, "readlink", lambda path: (_ for _ in ()).throw(FileNotFoundError(path)))
    monkeypatch.setattr(ProcProcesses, "_linkless_identity", staticmethod(lambda base: next(identities)))
    monkeypatch.setattr(ProcProcesses, "_mapped_files", staticmethod(lambda path: set()))
    with pytest.raises(IncompleteProcessScanError, match="identity changed"):
        ProcProcesses().open_paths()

@pytest.mark.parametrize("state,flags,expected", [("S", 0x00200000, ("S", 123)), ("Z", 0, ("Z", 123)), ("S", 0, None)])
def test_linkless_identity_parses_proc_stat(
    monkeypatch: pytest.MonkeyPatch, state: str, flags: int, expected: tuple[str, int] | None
) -> None:
    fields = [state] + ["0"] * 19
    fields[6] = str(flags)
    fields[19] = "123"
    monkeypatch.setattr(Path, "read_text", lambda self, **kwargs: "42 (name with ) parens) " + " ".join(fields))
    assert ProcProcesses._linkless_identity("/proc/42") == expected


def test_linkless_identity_refuses_malformed_stat(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Path, "read_text", lambda self, **kwargs: "not a proc stat")
    with pytest.raises(IncompleteProcessScanError, match="cannot verify process state"):
        ProcProcesses._linkless_identity("/proc/42")

def test_stale_prune_does_not_delete_on_incomplete_scan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "candidate"
    root.mkdir()
    stale = root / "old"
    stale.write_text("data")
    os.utime(stale, (1, 1))
    blocked = root / "blocked"
    blocked.mkdir()
    original = os.scandir

    def scandir(path: str, *args: object, **kwargs: object) -> os.ScandirIterator[str]:
        if str(path) == str(blocked):
            raise PermissionError("inaccessible")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(os, "scandir", scandir)
    with pytest.raises(IncompleteTreeError, match="cannot list stale candidate directory"):
        LocalFileSystem().prune_stale_files(str(root), 2, lambda: set())
    assert stale.read_text() == "data"


def test_stale_measurement_refuses_disappeared_directory(tmp_path: Path) -> None:
    with pytest.raises(IncompleteTreeError, match="cannot list stale candidate directory"):
        LocalFileSystem().stale_files(str(tmp_path / "gone"), 2)


@linux_only
def test_mapped_paths_preserve_non_utf8_bytes(tmp_path: Path) -> None:
    raw_path = os.fsencode(str(tmp_path)) + b"/candidate-\xff/in-use"
    maps = tmp_path / "maps"
    maps.write_bytes(b"1-2 r--p 00000000 00:00 1 " + raw_path + b"\n")
    observed = ProcProcesses._mapped_files(str(maps))
    assert in_use(os.fsdecode(os.path.dirname(raw_path)), observed)


@linux_only
def test_stale_prune_reports_unlink_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stale = tmp_path / "old"
    stale.write_text("data")
    os.utime(stale, (1, 1))

    def denied(path: str) -> None:
        raise PermissionError("denied")

    monkeypatch.setattr(os, "unlink", denied)
    with pytest.raises(IncompleteTreeError, match="cannot remove stale candidate entry"):
        LocalFileSystem().prune_stale_files(str(tmp_path), 2, lambda: set())
    assert stale.exists()


@linux_only
def test_stale_prune_reports_prior_unlink_on_later_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("a", "b"):
        path = tmp_path / name
        path.write_text("data")
        os.utime(path, (1, 1))
    real_unlink = os.unlink
    removed: list[str] = []

    def fail_second(path: str) -> None:
        if removed:
            raise PermissionError("second unlink denied")
        real_unlink(path)
        removed.append(path)

    monkeypatch.setattr(os, "unlink", fail_second)
    with pytest.raises(PartialPruneError) as failure:
        LocalFileSystem().prune_stale_files(str(tmp_path), 2, lambda: set())
    assert failure.value.removed_path_bytes_hex == tuple(os.fsencode(path).hex() for path in removed)
    assert failure.value.freed_bytes > 0
    assert len(list(tmp_path.iterdir())) == 1


@linux_only
@pytest.mark.parametrize("change", ["write", "read", "hardlink", "replace", "open"])
def test_stale_prune_rechecks_each_file_after_scan(tmp_path: Path, change: str) -> None:
    stale = tmp_path / "old"
    stale.write_text("old")
    os.utime(stale, (1, 1))

    def current_references() -> set[str]:
        if change == "write":
            stale.write_text("new")
        elif change == "read":
            os.utime(stale, (3, 1))
        elif change == "hardlink":
            os.link(stale, tmp_path / "linked")
        elif change == "replace":
            stale.unlink()
            stale.write_text("replacement")
        return {str(stale)} if change == "open" else set()

    assert LocalFileSystem().prune_stale_files(str(tmp_path), 2, current_references) == 0
    assert stale.exists()


@linux_only
def test_stale_prune_records_partial_result_when_later_process_scan_fails(tmp_path: Path) -> None:
    for name in ("a", "b"):
        path = tmp_path / name
        path.write_text("old")
        os.utime(path, (1, 1))
    calls = 0

    def current_references() -> set[str]:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise IncompleteProcessScanError("process scan denied")
        return set()

    with pytest.raises(PartialPruneError) as failure:
        LocalFileSystem().prune_stale_files(str(tmp_path), 2, current_references)
    assert len(failure.value.removed_path_bytes_hex) == 1
    assert failure.value.freed_bytes > 0
    assert len(list(tmp_path.iterdir())) == 1
