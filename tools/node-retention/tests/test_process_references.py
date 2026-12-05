from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Never

import psutil
import pytest

from node_retention.adapters.local import LocalFileSystem
from node_retention.adapters.process_references import ProcProcesses
from node_retention.domain.errors import IncompleteProcessScanError

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="requires Linux procfs or directory FDs")


def _stat_text(state: str, flags: int = 0) -> str:
    return f"42 (process ) name) {state} 1 1 1 0 -1 {flags} 0 0 0 0 0 0 0 0 20 0 1 0 123\n"


@pytest.fixture
def fake_process(tmp_path: Path) -> Path:
    proc = tmp_path / "proc" / "42"
    (proc / "fd").mkdir(parents=True)
    (proc / "stat").write_text(_stat_text("S"), encoding="ascii")
    (proc / "maps").touch()
    (proc / "cwd").symlink_to("/work")
    (proc / "exe").symlink_to("/bin/tool")
    return proc


def test_scan_includes_live_cwd_exe_descriptors_and_non_utf8_mappings(fake_process: Path) -> None:
    (fake_process / "fd" / "1").symlink_to("/candidate/open (deleted)")
    raw = b"/candidate-\xff/mapped"
    (fake_process / "maps").write_bytes(b"1-2 r--p 00000000 00:00 1 " + raw + b"\n")
    assert ProcProcesses(fake_process.parent).open_paths() == {
        "/work",
        "/bin/tool",
        "/candidate/open",
        os.fsdecode(raw),
    }


@pytest.mark.parametrize("denied", ["cwd", "fd", "maps", "stat"])
def test_permissions_abort_scan_without_retry(fake_process: Path, denied: str, monkeypatch: pytest.MonkeyPatch) -> None:
    open_at, readlink = os.open, os.readlink
    denied_calls = 0
    if denied == "stat":
        (fake_process / "cwd").unlink()

    def refuse_if_denied(path: str | Path) -> None:
        nonlocal denied_calls
        if path == denied:
            denied_calls += 1
            raise PermissionError(str(path))

    def guarded_open(path: str | Path, flags: int, *, dir_fd: int | None = None) -> int:
        refuse_if_denied(path)
        return open_at(path, flags, dir_fd=dir_fd)

    def guarded_readlink(path: str, *, dir_fd: int) -> str:
        refuse_if_denied(path)
        return readlink(path, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", guarded_open)
    monkeypatch.setattr(os, "readlink", guarded_readlink)
    with pytest.raises(IncompleteProcessScanError, match="cannot inspect process references") as failure:
        ProcProcesses(fake_process.parent).open_paths()
    assert isinstance(failure.value.__cause__, PermissionError)
    assert denied_calls == 1


@pytest.mark.parametrize("states,flags", [(("S", "R", "D"), 0x00200000), (("Z", "Z", "Z"), 0)])
def test_linkless_process_preserves_paths_across_scheduler_states(
    fake_process: Path, states: tuple[str, ...], flags: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    (fake_process / "cwd").unlink()
    (fake_process / "exe").unlink()
    (fake_process / "fd" / "7").symlink_to("/protected")
    state_values = iter(states)
    stat = fake_process / "stat"
    open_at = os.open

    def changing_stat(path: str | Path, mode: int, *, dir_fd: int | None = None) -> int:
        if path == "stat":
            stat.write_text(_stat_text(next(state_values), flags), encoding="ascii")
        return open_at(path, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", changing_stat)
    assert ProcProcesses(fake_process.parent).open_paths() == {"/protected"}


def test_bad_proc_metadata_remains_explicit_failure(fake_process: Path) -> None:
    (fake_process / "cwd").unlink()
    (fake_process / "stat").write_text("42 (malformed) S", encoding="ascii")
    with pytest.raises(IncompleteProcessScanError, match="cannot inspect process references"):
        ProcProcesses(fake_process.parent).open_paths()


def test_individually_closed_descriptor_does_not_hide_open_file(
    fake_process: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (fake_process / "fd" / "1").symlink_to("/closed")
    (fake_process / "fd" / "2").symlink_to("/protected")
    readlink = os.readlink

    def close_one(path: str, *, dir_fd: int) -> str:
        if path == "1":
            raise FileNotFoundError(path)
        return readlink(path, dir_fd=dir_fd)

    monkeypatch.setattr(os, "readlink", close_one)
    assert "/protected" in ProcProcesses(fake_process.parent).open_paths()


@pytest.mark.parametrize(
    ("exception", "message"),
    [
        (psutil.ZombieProcess, "process remains"),
        (psutil.AccessDenied, "cannot verify process exit"),
        (psutil.NoSuchProcess, "ID occupied"),
    ],
)
def test_incomplete_still_present_process_is_never_skipped(
    fake_process: Path, exception: type[psutil.Error], message: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    (fake_process / "cwd").unlink()

    def lookup(pid: int) -> Never:
        raise exception(pid)

    monkeypatch.setattr(psutil, "Process", lookup)
    with pytest.raises(IncompleteProcessScanError, match=message):
        ProcProcesses(fake_process.parent).open_paths()


def test_missing_reference_from_known_live_process_fails_after_one_recheck(
    fake_process: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (fake_process / "cwd").unlink()
    live_process = psutil.Process()
    monkeypatch.setattr(psutil, "Process", lambda pid: live_process)
    with pytest.raises(IncompleteProcessScanError, match="process remains"):
        ProcProcesses(fake_process.parent).open_paths()


def test_live_pid_reuse_aborts_even_after_all_old_references_were_read(
    fake_process: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    read_paths = ProcProcesses._read_paths

    def scan_and_replace(proc_dir: int) -> set[str]:
        paths = read_paths(proc_dir)
        fake_process.rename(fake_process.with_name("previous"))
        fake_process.mkdir()
        return paths

    monkeypatch.setattr(ProcProcesses, "_read_paths", staticmethod(scan_and_replace))
    with pytest.raises(IncompleteProcessScanError, match="identity changed"):
        ProcProcesses(fake_process.parent).open_paths()


def test_same_pinned_process_is_reobserved_once_on_transient_missing_link(
    fake_process: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    readlink = os.readlink
    attempts: list[int] = []

    def transient(path: str, *, dir_fd: int) -> str:
        if path == "cwd":
            attempts.append(dir_fd)
            if len(attempts) == 1:
                raise FileNotFoundError(path)
        return readlink(path, dir_fd=dir_fd)

    monkeypatch.setattr(os, "readlink", transient)
    assert "/work" in ProcProcesses(fake_process.parent).open_paths()
    assert len(attempts) == 2 and attempts[0] == attempts[1]


def test_prune_during_real_pid_exit_keeps_live_open_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    candidate = tmp_path / "candidate"
    candidate.mkdir()
    open_file = candidate / "active"
    stale = candidate / "stale"
    for path in (open_file, stale):
        path.write_bytes(b"x" * 4096)
        os.utime(path, (1, 1))
    cutoff = time.time()
    assert stale.stat().st_atime < cutoff
    with subprocess.Popen(
        [sys.executable, "-c", "import sys; f=open(sys.argv[1]); print('ready',flush=True); sys.stdin.read()", str(open_file)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as holder, subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE
    ) as exiting:
        assert holder.stdout is not None
        assert holder.stdout.readline() == "ready\n"
        os.utime(open_file, (1, 1))
        assert open_file.stat().st_atime < cutoff
        scanner = ProcProcesses()
        monkeypatch.setattr(scanner, "_proc_pids", lambda: [exiting.pid, holder.pid])
        readlink = os.readlink
        observed_exit = False

        def reap_after_directory_open(path: str, *, dir_fd: int) -> str:
            nonlocal observed_exit
            if not observed_exit and path == "cwd":
                assert exiting.stdin is not None
                exiting.stdin.close()
                assert exiting.wait(timeout=5) == 0
                observed_exit = True
            return readlink(path, dir_fd=dir_fd)

        monkeypatch.setattr(os, "readlink", reap_after_directory_open)
        try:
            LocalFileSystem().prune_stale_files(str(candidate), cutoff, scanner.open_paths)
            assert observed_exit
            assert not stale.exists()
            assert open_file.exists()
        finally:
            assert holder.stdin is not None
            holder.stdin.close()
            holder.wait(timeout=5)
