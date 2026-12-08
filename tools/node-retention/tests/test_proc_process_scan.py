"""Process table scan: what live processes hold, and the races of a /proc walk (docs/adr/node_disk_retention_adr.md)."""

from __future__ import annotations

import os
import sys
from collections.abc import Iterable
from pathlib import Path

import pytest

from node_retention.adapters.proc_processes import PROCESS_SCAN_ATTEMPTS, ProcIdentity, ProcProcesses
from node_retention.domain.errors import IncompleteProcessScanError
from node_retention.domain.rules import in_use

linux_only = pytest.mark.skipif(sys.platform != "linux", reason="adapter targets Linux (/proc)")

USER = ProcIdentity(start=500, state="S", kthread=False)
KWORKER = ProcIdentity(start=90, state="I", kthread=True)
ZOMBIE = ProcIdentity(start=500, state="Z", kthread=False)


def _identities(monkeypatch: pytest.MonkeyPatch, values: Iterable[ProcIdentity | None]) -> list[str]:
    """Answer each identity read with the next value; the last one repeats. Returns the bases read."""
    queue, reads = list(values), []

    def identity(base: str) -> ProcIdentity | None:
        reads.append(base)
        return queue.pop(0) if len(queue) > 1 else queue[0]

    monkeypatch.setattr(ProcProcesses, "_identity", staticmethod(identity))
    return reads


def _one_pid(monkeypatch: pytest.MonkeyPatch, descriptors: list[str] | None = None) -> None:
    monkeypatch.setattr(os, "listdir", lambda path: ["42"] if path == "/proc" else (descriptors or []))
    monkeypatch.setattr(ProcProcesses, "_mapped_files", staticmethod(lambda path: set()))


def test_inaccessible_descriptors_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    def listdir(path: str) -> list[str]:
        if path == "/proc":
            return ["42"]
        raise PermissionError("descriptor namespace denied")

    _identities(monkeypatch, [USER])
    monkeypatch.setattr(os, "listdir", listdir)
    monkeypatch.setattr(os, "readlink", lambda path: "/safe")
    with pytest.raises(IncompleteProcessScanError, match="cannot inspect process descriptors") as failure:
        ProcProcesses().open_paths()
    assert isinstance(failure.value.__cause__, PermissionError)


def test_inaccessible_mapping_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    def inaccessible(*args: object, **kwargs: object) -> None:
        raise PermissionError("mapping namespace denied")

    monkeypatch.setattr("builtins.open", inaccessible)
    with pytest.raises(IncompleteProcessScanError, match="cannot inspect process mappings") as failure:
        ProcProcesses._mapped_files("/proc/42/maps")
    assert isinstance(failure.value.__cause__, PermissionError)


@linux_only
def test_mapped_paths_preserve_non_utf8_bytes(tmp_path: Path) -> None:
    raw_path = os.fsencode(str(tmp_path)) + b"/candidate-\xff/in-use"
    maps = tmp_path / "maps"
    maps.write_bytes(b"1-2 r--p 00000000 00:00 1 " + raw_path + b"\n")
    assert in_use(os.fsdecode(os.path.dirname(raw_path)), ProcProcesses._mapped_files(str(maps)))


def test_vanished_descriptor_does_not_hide_a_later_open_path(monkeypatch: pytest.MonkeyPatch) -> None:
    _identities(monkeypatch, [USER])
    _one_pid(monkeypatch, ["1", "2"])

    def readlink(path: str) -> str:
        if path.endswith("/fd/1"):
            raise FileNotFoundError(path)
        return "/candidate/in-use" if path.endswith("/fd/2") else "/elsewhere"

    monkeypatch.setattr(os, "readlink", readlink)
    assert in_use("/candidate", ProcProcesses().open_paths())


@pytest.mark.parametrize("identity", [KWORKER, ZOMBIE])
def test_linkless_process_is_accepted_and_its_descriptors_are_read(
    monkeypatch: pytest.MonkeyPatch, identity: ProcIdentity
) -> None:
    _identities(monkeypatch, [identity])
    _one_pid(monkeypatch, ["1"])

    def readlink(path: str) -> str:
        if path.endswith(("/cwd", "/exe")):
            raise FileNotFoundError(path)
        return "/candidate/in-use"

    monkeypatch.setattr(os, "readlink", readlink)
    assert in_use("/candidate", ProcProcesses().open_paths())


def test_a_kernel_thread_changing_state_during_the_scan_is_the_same_process(monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression: a kworker went I -> R -> D between reads and 0.14.2 failed the run with 'identity changed'."""
    flips = [KWORKER._replace(state=state) for state in ("I", "R", "D", "I", "S")]
    reads = _identities(monkeypatch, flips)
    _one_pid(monkeypatch)
    monkeypatch.setattr(os, "readlink", lambda path: (_ for _ in ()).throw(FileNotFoundError(path)))
    assert ProcProcesses().open_paths() == set()
    assert len(reads) == 4  # one read before, one per missing link, one at the end: a single pass, no retry


def test_a_process_that_exits_during_the_scan_keeps_what_was_seen(monkeypatch: pytest.MonkeyPatch) -> None:
    _identities(monkeypatch, [USER, None])
    _one_pid(monkeypatch)

    def readlink(path: str) -> str:
        if path.endswith("/cwd"):
            return "/candidate/cwd"
        raise ProcessLookupError(path)  # ESRCH: the task exited after the cwd read

    monkeypatch.setattr(os, "readlink", readlink)
    assert in_use("/candidate", ProcProcesses().open_paths())


def test_a_process_gone_before_it_is_read_is_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    _identities(monkeypatch, [None])
    _one_pid(monkeypatch)
    monkeypatch.setattr(os, "readlink", lambda path: pytest.fail("a gone process must not be read"))
    assert ProcProcesses().open_paths() == set()


def test_a_zombie_reaped_during_the_scan_is_tolerated(monkeypatch: pytest.MonkeyPatch) -> None:
    _identities(monkeypatch, [ZOMBIE, ZOMBIE, ZOMBIE, None])
    _one_pid(monkeypatch)
    monkeypatch.setattr(os, "readlink", lambda path: (_ for _ in ()).throw(FileNotFoundError(path)))
    assert ProcProcesses().open_paths() == set()


def test_an_exit_in_progress_is_read_again_until_it_settles(monkeypatch: pytest.MonkeyPatch) -> None:
    # First pass: a user task without its cwd (exiting); second pass: the same task is a zombie.
    reads = _identities(monkeypatch, [USER, USER, ZOMBIE])
    _one_pid(monkeypatch)
    monkeypatch.setattr(os, "readlink", lambda path: (_ for _ in ()).throw(FileNotFoundError(path)))
    assert ProcProcesses().open_paths() == set()
    assert len(reads) > 2


def test_pid_reuse_reads_the_new_process_and_drops_the_old_one(monkeypatch: pytest.MonkeyPatch) -> None:
    old, new = USER, USER._replace(start=777)
    _identities(monkeypatch, [old, new, new])
    _one_pid(monkeypatch, ["1"])
    seen: list[str] = []

    def readlink(path: str) -> str:
        seen.append(path)
        holder = "/old" if len(seen) <= 3 else "/candidate"
        return f"{holder}/{path.rsplit('/', 1)[-1]}"

    monkeypatch.setattr(os, "readlink", readlink)
    paths = ProcProcesses().open_paths()
    assert in_use("/candidate", paths)
    assert not in_use("/old", paths)


def test_a_pid_that_never_settles_fails_closed_after_the_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    starts = iter(range(1000, 2000))
    reads: list[str] = []

    def identity(base: str) -> ProcIdentity:
        reads.append(base)
        return USER._replace(start=next(starts))

    monkeypatch.setattr(ProcProcesses, "_identity", staticmethod(identity))
    _one_pid(monkeypatch)
    monkeypatch.setattr(os, "readlink", lambda path: "/safe")
    expected = rf"identity changed during scan: /proc/42 \(unsettled after {PROCESS_SCAN_ATTEMPTS} reads\)"
    with pytest.raises(IncompleteProcessScanError, match=expected):
        ProcProcesses().open_paths()
    assert len(reads) == 2 * PROCESS_SCAN_ATTEMPTS


def test_a_live_user_process_without_its_links_fails_closed_after_the_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    _identities(monkeypatch, [USER])
    _one_pid(monkeypatch)
    monkeypatch.setattr(os, "readlink", lambda path: (_ for _ in ()).throw(FileNotFoundError(path)))
    with pytest.raises(IncompleteProcessScanError, match="process reference vanished while process remains"):
        ProcProcesses().open_paths()


def test_attempts_below_one_are_refused() -> None:
    with pytest.raises(ValueError, match="at least 1"):
        ProcProcesses(attempts=0)


def _stat_line(state: str, flags: int, start: int, comm: str = "name with ) parens") -> str:
    fields = [state] + ["0"] * 19
    fields[6], fields[19] = str(flags), str(start)
    return f"42 ({comm}) " + " ".join(fields)


@pytest.mark.parametrize(
    "state,flags,expected",
    [
        ("I", 0x00200000, ProcIdentity(123, "I", True)),
        ("Z", 0, ProcIdentity(123, "Z", False)),
        ("S", 0, ProcIdentity(123, "S", False)),
    ],
)
def test_identity_parses_proc_stat(
    monkeypatch: pytest.MonkeyPatch, state: str, flags: int, expected: ProcIdentity
) -> None:
    monkeypatch.setattr(Path, "read_text", lambda self, **kwargs: _stat_line(state, flags, 123))
    assert ProcProcesses._identity("/proc/42") == expected
    assert expected.linkless is (state == "Z" or bool(flags))


def test_identity_ignores_a_non_ascii_command_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Path, "read_text", lambda self, **kwargs: _stat_line("S", 0, 9, comm="caf\xe9"))
    assert ProcProcesses._identity("/proc/42") == ProcIdentity(9, "S", False)


@pytest.mark.parametrize("gone", [FileNotFoundError, ProcessLookupError])
def test_identity_of_a_gone_process_is_none(monkeypatch: pytest.MonkeyPatch, gone: type[OSError]) -> None:
    monkeypatch.setattr(Path, "read_text", lambda self, **kwargs: (_ for _ in ()).throw(gone("gone")))
    assert ProcProcesses._identity("/proc/42") is None


@pytest.mark.parametrize("text", ["not a proc stat", "42 (x) S 1 2"])
def test_identity_refuses_malformed_stat(monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    monkeypatch.setattr(Path, "read_text", lambda self, **kwargs: text)
    with pytest.raises(IncompleteProcessScanError, match="cannot verify process state"):
        ProcProcesses._identity("/proc/42")


def test_identity_refuses_unreadable_stat(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Path, "read_text", lambda self, **kwargs: (_ for _ in ()).throw(PermissionError("denied")))
    with pytest.raises(IncompleteProcessScanError, match="cannot verify process state"):
        ProcProcesses._identity("/proc/42")


@pytest.mark.skipif(sys.platform != "linux" or os.geteuid() != 0, reason="reading every pid's links needs root")
def test_the_real_process_table_scans_and_sees_this_process(tmp_path: Path) -> None:
    held = tmp_path / "held"
    with held.open("w"):
        assert in_use(str(tmp_path), ProcProcesses().open_paths())
