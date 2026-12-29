from __future__ import annotations

import mmap
import os
import select
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import ExitStack, chdir, contextmanager
from dataclasses import dataclass
from pathlib import Path

import pytest
from pydantic import BaseModel, ConfigDict, Field

from node_retention.adapters.handle_tree import LinuxTargetInventory
from node_retention.adapters.procfs.namespace_files import inspect_namespace_file
from node_retention.adapters.procfs.namespaces import LinuxNamespaces
from node_retention.adapters.procfs.path_identity import describe_descriptor, identity, observe_directory
from node_retention.adapters.procfs.references import ThreadReferences
from node_retention.application.handle_scan import HandleScanner, HandleStatus, LsofObservation
from node_retention.application.namespaces import NamespaceInspector
from node_retention.domain.handles import MountRecord, TargetSnapshot, ThreadIdentity
from node_retention.domain.proc_stat import parse_proc_stat

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="native Linux procfs fixture")


def own_thread() -> ThreadIdentity:
    pid, tid = os.getpid(), threading.get_native_id()
    base = Path(f"/proc/{pid}/task/{tid}")
    value = parse_proc_stat((base / "stat").read_text())
    root = observe_directory(base / "root", follow_symlinks=True)
    return ThreadIdentity(pid=pid, tid=tid, start_ticks=value.start_ticks, proc_inode=base.stat().st_ino,
                          mount_namespace=os.readlink(base / "ns/mnt"), linkless=False,
                          root_identity=root.file, root_mount_id=root.mount_id)


def tree(target: Path) -> TargetSnapshot:
    return LinuxTargetInventory(clock=time.monotonic, max_entries=1000).snapshot(target, time.monotonic() + 5)


def test_native_descriptor_alias_is_matched_by_identity_not_name(tmp_path: Path) -> None:
    target = tmp_path / "tree"
    target.mkdir()
    item = target / "file"
    item.write_bytes(b"payload")
    alias = tmp_path / "io_uring.c"
    os.link(item, alias)
    observed = tree(target)
    thread = own_thread()
    assert thread.mount_namespace is not None
    with alias.open("rb"):
        references, issues = ThreadReferences(clock=time.monotonic).inspect(
            thread, frozenset(observed.identities), time.monotonic() + 5,
            visible_mount_namespaces=frozenset({thread.mount_namespace}),
        )
        assert any(reference.kind == "fd" and reference.identity == identity(item.stat()) for reference in references)
        assert issues == []


def test_root_rejects_loop_without_resolve(tmp_path: Path) -> None:
    loop = tmp_path / "loop"
    loop.symlink_to(loop, target_is_directory=True)
    with pytest.raises(ValueError, match="symlink"):
        tree(loop / "tree")


def test_root_rejects_swapped_ancestor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    parent = tmp_path / "parent"
    outside = tmp_path / "outside"
    for base in (parent, outside):
        (base / "tree").mkdir(parents=True)
    original = os.open

    def swap(name, flags, *args, **kwargs):
        if name == "parent" and not parent.is_symlink():
            parent.rename(tmp_path / "old")
            parent.symlink_to(outside, target_is_directory=True)
        return original(name, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", swap)
    with pytest.raises(ValueError, match="symlink"):
        tree(parent / "tree")
    assert parent.is_symlink()


def test_inventory_rejects_swapped_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "tree"
    branch = target / "branch"
    branch.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "foreign").touch()
    original = os.open

    def swap(name, flags, *args, **kwargs):
        if name == "branch" and kwargs.get("dir_fd") is not None:
            branch.rename(tmp_path / "old")
            branch.symlink_to(outside, target_is_directory=True)
        return original(name, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", swap)
    with pytest.raises((NotADirectoryError, PermissionError)):
        tree(target)
    assert branch.is_symlink()


def test_inventory_stops_before_queuing_excess_children(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("first", "second"):
        (tmp_path / name).touch()
    scan = os.scandir

    @contextmanager
    def bounded(path):
        with scan(path) as children:
            def entries():
                yield next(children)
                pytest.fail("read beyond the first excess entry")
            yield entries()

    monkeypatch.setattr(os, "scandir", bounded)
    with pytest.raises(ValueError, match="entry limit"):
        LinuxTargetInventory(clock=time.monotonic, max_entries=1).snapshot(tmp_path, time.monotonic() + 5)


def test_native_mapping_is_observed_after_its_fd_has_closed(tmp_path: Path) -> None:
    target = tmp_path / "tree"
    target.mkdir()
    item = target / "mapped"
    item.write_bytes(b"payload")
    descriptor = os.open(item, os.O_RDONLY)
    try:
        if sys.version_info >= (3, 13):
            mapping = mmap.mmap(descriptor, 0, access=mmap.ACCESS_READ, trackfd=False)
        else:
            # Python 3.12 retains an internal duplicate of the caller's descriptor.
            mapping = mmap.mmap(descriptor, 0, access=mmap.ACCESS_READ)
    finally:
        os.close(descriptor)
    try:
        observed = tree(target)
        thread = own_thread()
        assert thread.mount_namespace is not None
        references, issues = ThreadReferences(clock=time.monotonic).inspect(
            thread, frozenset(observed.identities), time.monotonic() + 5,
            visible_mount_namespaces=frozenset({thread.mount_namespace}),
        )
        assert any(reference.kind == "mmap" and reference.identity == identity(item.stat()) for reference in references)
        if sys.version_info >= (3, 13):
            assert not any(reference.kind == "fd" and reference.identity == identity(item.stat()) for reference in references)
        assert issues == []
    finally:
        mapping.close()


def test_native_cwd_and_recycled_proc_directory_fail_closed(tmp_path: Path) -> None:
    target = tmp_path / "tree"
    target.mkdir()
    observed = tree(target)
    with chdir(target):
        thread = own_thread()
        assert thread.mount_namespace is not None
        reader = ThreadReferences(clock=time.monotonic)
        references, issues = reader.inspect(thread, frozenset(observed.identities), time.monotonic() + 5,
                                             visible_mount_namespaces=frozenset({thread.mount_namespace}))
        assert any(reference.kind == "cwd" for reference in references)
        assert issues == []
        replacement = thread.model_copy(update={"proc_inode": thread.proc_inode + 1})
        references, issues = reader.inspect(replacement, frozenset(observed.identities), time.monotonic() + 5,
                                             visible_mount_namespaces=frozenset({thread.mount_namespace}))
        assert references == []
        assert issues


def test_native_namespace_descriptor_needs_a_verified_thread_view(tmp_path: Path) -> None:
    target = tmp_path / "tree"
    target.mkdir()
    observed = tree(target)
    thread = own_thread()
    descriptor = os.open("/proc/self/ns/mnt", os.O_RDONLY | os.O_CLOEXEC)
    try:
        _, issues = ThreadReferences(clock=time.monotonic).inspect(
            thread, frozenset(observed.identities), time.monotonic() + 5,
            visible_mount_namespaces=frozenset(),
        )
        assert any("pinned mount namespace" in issue for issue in issues)
    finally:
        os.close(descriptor)


def test_native_target_inventory_rejects_symlinks_and_entry_overflow(tmp_path: Path) -> None:
    target = tmp_path / "tree"
    target.mkdir()
    (target / "file").write_text("data")
    alias = tmp_path / "alias"
    alias.symlink_to(target, target_is_directory=True)
    with pytest.raises(ValueError, match="symlink"):
        tree(alias)
    with pytest.raises(ValueError, match="entry limit"):
        LinuxTargetInventory(clock=time.monotonic, max_entries=1).snapshot(target, time.monotonic() + 5)


@pytest.mark.parametrize("kind", ["mnt", "net"])
def test_native_nsfs_ioctl_classifies_without_entering_the_namespace(kind: str) -> None:
    original = os.readlink("/proc/self/ns/mnt")
    descriptor = os.open(f"/proc/self/ns/{kind}", os.O_RDONLY | os.O_CLOEXEC)
    try:
        observed = describe_descriptor(descriptor)
        mount = MountRecord(mount_id=observed.mount_id, parent_id=1,
                            major=observed.file.major, minor=observed.file.minor,
                            root="/", point=f"/{descriptor}", filesystem="nsfs", options=())
        result = inspect_namespace_file(mount, Path("/proc/self/fd"))
        assert result == (original if kind == "mnt" else None)
        assert os.readlink("/proc/self/ns/mnt") == original
        wrong = mount.model_copy(update={"mount_id": observed.mount_id + 1})
        with pytest.raises(ValueError, match="does not match"):
            inspect_namespace_file(wrong, Path("/proc/self/fd"))
    finally:
        os.close(descriptor)


def test_native_descriptor_denial_does_not_hide_an_independent_mapping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "tree"
    target.mkdir()
    item = target / "mapped"
    item.write_bytes(b"payload")
    with item.open("rb") as handle, mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) as mapping:
        assert mapping[:1] == b"p"
        observed = tree(target)
        thread = own_thread()
        assert thread.mount_namespace is not None
        reader = ThreadReferences(clock=time.monotonic)

        def denied(*args: object) -> None:
            raise PermissionError("fixture descriptor-table denial")

        monkeypatch.setattr(reader, "_descriptors", denied)
        references, issues = reader.inspect(thread, frozenset(observed.identities), time.monotonic() + 5,
                                            visible_mount_namespaces=frozenset({thread.mount_namespace}))
        assert any(reference.kind == "mmap" and reference.identity == identity(item.stat()) for reference in references)
        assert any("descriptor table incomplete (PermissionError)" in issue for issue in issues)


class NegativeLsof:
    def inspect(self, target: Path) -> LsofObservation:
        return LsofObservation(1, "", "")


class NamespaceReady(BaseModel):
    model_config = ConfigDict(extra="forbid")
    pid: int = Field(gt=0, strict=True)
    namespace: str = Field(pattern=r"^mnt:\[\d+\]$")


@dataclass(frozen=True)
class NamespaceChild:
    ready: NamespaceReady
    process: subprocess.Popen[str]


def _mapping_denied(returncode: int, error: str) -> bool:
    return returncode == 1 and error.strip() == (
        "unshare: write failed /proc/self/uid_map: Operation not permitted"
    )


def test_mapping_denial_is_specific_to_unshare_setup() -> None:
    denial = "unshare: write failed /proc/self/uid_map: Operation not permitted\n"
    assert _mapping_denied(1, denial)
    assert not _mapping_denied(0, denial)
    assert not _mapping_denied(1, denial + "unexpected child error")
    assert not _mapping_denied(1, "mount: Operation not permitted")


@contextmanager
def namespace_fixture(target: Path, alias: Path) -> Iterator[NamespaceChild]:
    unshare = shutil.which("unshare")
    if unshare is None or shutil.which("mount") is None:
        pytest.skip("native namespace fixture requires installed util-linux tools")
    args = [unshare, "--user", "--map-root-user", "--mount", "--propagation", "private", "--fork",
            "--kill-child=SIGKILL", sys.executable, str(Path(__file__).with_name("namespace_fixture.py")),
            str(target), str(alias), os.readlink("/proc/self/ns/mnt")]
    environment = {**os.environ, "LC_ALL": "C", "NO_COLOR": "1", "TERM": "dumb"}
    with subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=True, env=environment) as child:
        became_ready = False
        try:
            assert child.stdout is not None
            ready, _, _ = select.select([child.stdout], [], [], 5)
            if not ready:
                raise TimeoutError("private namespace fixture did not become ready")
            line = child.stdout.readline(4096)
            if not line:
                _, error = child.communicate(timeout=5)
                if _mapping_denied(child.returncode, error):
                    pytest.skip("host denied unshare uid_map; native namespace behavior not exercised")
                if child.returncode != 0 and "unshare failed: Operation not permitted" in error:
                    pytest.skip("host policy denies the disposable unprivileged user/mount namespace fixture")
                raise RuntimeError(f"namespace fixture exited without readiness: {error[-1000:]}")
            value = NamespaceReady.model_validate_json(line)
            if value.namespace == os.readlink("/proc/self/ns/mnt"):
                raise ValueError("fixture did not enter a distinct private mount namespace")
            became_ready = True
            yield NamespaceChild(ready=value, process=child)
        finally:
            if child.poll() is None:
                try:
                    # The EOF diagnostic may already have started communicate().
                    child.communicate(input="\n" if became_ready else None, timeout=5)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.communicate(timeout=5)
            if became_ready and child.returncode != 0:
                raise RuntimeError(f"private namespace fixture teardown failed: exit={child.returncode}")


def reduced_inspector(monkeypatch: pytest.MonkeyPatch, pids: list[int]) -> NamespaceInspector:
    # Explicit reduced-census fixture, not evidence of a host-wide negative scan.
    monkeypatch.setattr("node_retention.adapters.procfs.namespaces.psutil.pids", lambda: pids)
    return NamespaceInspector(
        LinuxTargetInventory(clock=time.monotonic, max_entries=1000),
        LinuxNamespaces(ThreadReferences(clock=time.monotonic), clock=time.monotonic, max_threads=1000),
        clock=time.monotonic, expected_pid_namespace=os.readlink("/proc/self/ns/pid"), budget_seconds=10,
    )


def test_native_ancestor_bind_in_another_namespace_is_in_use(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    parent = tmp_path / "source"
    parent.mkdir()
    target = parent / "tree"
    target.mkdir()
    alias = tmp_path / "alias"
    alias.mkdir()
    with namespace_fixture(parent, alias) as child:
        coverage = reduced_inspector(monkeypatch, [os.getpid(), child.ready.pid])
        result = HandleScanner(NegativeLsof(), coverage).inspect(target)
        assert result.status is HandleStatus.IN_USE
        assert result.namespace is not None
        assert any(reference.kind == "mount" for reference in result.namespace.references)


def test_native_orphan_namespace_pin_is_unknown_not_clear(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "source"
    target.mkdir()
    alias = tmp_path / "alias"
    alias.mkdir()
    with ExitStack() as pin:
        with namespace_fixture(target, alias) as child:
            descriptor = os.open(f"/proc/{child.ready.pid}/ns/mnt", os.O_RDONLY | os.O_CLOEXEC)
            pin.callback(os.close, descriptor)
        coverage = reduced_inspector(monkeypatch, [os.getpid()])
        result = HandleScanner(NegativeLsof(), coverage).inspect(target)
        assert result.status is HandleStatus.UNKNOWN
        assert result.namespace is not None
        assert any("pinned mount namespace" in issue for issue in result.namespace.issues)
