"""Exercise the production composition root; replace only platform I/O at its adapter methods."""

import json
from pathlib import Path, PurePosixPath

import pytest
from typer.testing import CliRunner

from node_retention.adapters.handle_tree import LinuxTargetInventory
from node_retention.adapters.lsof_scan import LsofCommand
from node_retention.adapters.procfs.namespaces import LinuxNamespaces
from node_retention.application.handle_scan import LsofObservation
from node_retention.cli import app
from node_retention.domain.handles import (
    FileIdentity,
    HandleReference,
    MountView,
    ProcessScan,
    TargetRoot,
    TargetSnapshot,
    ThreadIdentity,
)


@pytest.mark.parametrize("scope,positive,status,exit_code", [
    ("pid:[30]", False, "clear", 0),
    ("pid:[31]", False, "unknown", 2),
    ("pid:[30]", True, "in_use", 1),
    (None, False, "unknown", 2),
])
def test_cli_wires_real_inspector_without_destructive_retention_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scope: str | None, positive: bool, status: str, exit_code: int,
) -> None:
    monkeypatch.delenv("NODE_RETENTION_INSPECTION_EXPECTED_PID_NAMESPACE", raising=False)
    root = FileIdentity(major=0, minor=17, inode=1)
    view = MountView(namespace="mnt:[50]", root_identity=root, root_mount_id=10)
    thread = ThreadIdentity(pid=10, tid=10, start_ticks=100, proc_inode=1000, mount_namespace=view.namespace,
                            linkless=False, root_identity=root, root_mount_id=10)
    calls: list[str] = []

    def snapshot(self: LinuxTargetInventory, target: Path, deadline: float) -> TargetSnapshot:
        calls.append("target")
        assert target == tmp_path
        return TargetSnapshot(target=target, identities=(root,), fingerprint="a" * 64,
                              roots=(TargetRoot(major=0, minor=17, root=PurePosixPath("/tree"),
                                                view=PurePosixPath("/tree")),), entries=1)

    def scan(self: LinuxNamespaces, target: TargetSnapshot, deadline: float) -> ProcessScan:
        calls.append("procfs")
        references = (HandleReference(kind="fd", pid=10, tid=10, location="/alias", identity=root),) if positive else ()
        return ProcessScan(pid_namespace_before="pid:[30]", pid_namespace_after="pid:[30]", before=(thread,),
                           after=(thread,), mount_namespaces=(view.namespace,), mount_views=(view,),
                           references=references, issues=())

    monkeypatch.setattr(LinuxTargetInventory, "snapshot", snapshot)
    monkeypatch.setattr(LinuxNamespaces, "scan", scan)
    monkeypatch.setattr(LsofCommand, "inspect", lambda self, path: LsofObservation(1, "", ""))
    args = ["inspect-handles", str(tmp_path)]
    if scope is not None:
        args.extend(["--expected-pid-namespace", scope])
    result = CliRunner().invoke(app, args)
    assert result.exit_code == exit_code, result.output
    value = json.loads(result.stdout)
    assert value["status"] == status
    assert value["namespace_observation"]["complete"] is (scope == "pid:[30]")
    assert calls == (["target", "procfs", "target"] if scope is not None else [])


@pytest.mark.parametrize("scope", [[], ["--expected-pid-namespace", "pid:[30]"]])
def test_lsof_ancestor_swap_vetoes_without_attribution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scope: list[str],
) -> None:
    parent = tmp_path / "parent"
    target = parent / "tree"
    target.mkdir(parents=True)
    outside = tmp_path / "outside"
    (outside / "tree").mkdir(parents=True)

    def swap(self: LsofCommand, path: Path) -> LsofObservation:
        parent.rename(tmp_path / "original")
        outside.rename(parent)
        return LsofObservation(0, f"p98123\nf44\nn{path}/foreign-file\n", "")

    monkeypatch.setattr(LsofCommand, "inspect", swap)
    result = CliRunner().invoke(app, ["inspect-handles", str(target), *scope])
    assert result.exit_code == 1, result.output
    value = json.loads(result.stdout)
    assert value["status"] == "in_use"
    assert value["lsof_references"] == []
    assert value["lsof_details_withheld"] is True
    assert "98123" not in result.output and "foreign-file" not in result.output


def test_invalid_namespace_scope_is_a_usage_error_not_a_success(tmp_path: Path) -> None:
    result = CliRunner().invoke(app, ["inspect-handles", str(tmp_path), "--expected-pid-namespace", "guess"])
    assert result.exit_code == 2
    assert "invalid inspection scope" in result.output
