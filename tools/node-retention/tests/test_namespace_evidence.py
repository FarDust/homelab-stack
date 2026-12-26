from pathlib import Path, PurePosixPath

import pytest

from node_retention.application.handle_scan import HandleScanner, HandleStatus, LsofObservation
from node_retention.application.namespaces import NamespaceInspector
from node_retention.domain.handles import (
    FileIdentity,
    HandleReference,
    MountRecord,
    MountView,
    NamespaceObservation,
    ProcessScan,
    TargetRoot,
    TargetSnapshot,
    ThreadIdentity,
)
from node_retention.domain.mountinfo import parse_mountinfo, pinned_mount_namespace, references_target, target_roots

TARGET = Path.cwd()
ROOT = FileIdentity(major=0, minor=17, inode=1)
VIEW = MountView(namespace="mnt:[50]", root_identity=ROOT, root_mount_id=10)
THREAD = ThreadIdentity(pid=10, tid=10, start_ticks=100, proc_inode=1000, mount_namespace="mnt:[50]", linkless=False,
                        root_identity=ROOT, root_mount_id=10)


def inventory(target: Path = TARGET, fingerprint: str = "a" * 64) -> TargetSnapshot:
    return TargetSnapshot(target=target, identities=frozenset({FileIdentity(major=0, minor=17, inode=30)}),
                          fingerprint=fingerprint, roots=(TargetRoot(major=0, minor=17, root=PurePosixPath("/work/tree"),
                                                                    view=PurePosixPath("/work/tree")),),
                          entries=1)


def processes(**changes: object) -> ProcessScan:
    value = dict(pid_namespace_before="pid:[30]", pid_namespace_after="pid:[30]",
                 before=frozenset({THREAD}), after=frozenset({THREAD}), mount_namespaces=("mnt:[50]",),
                 mount_views=frozenset({VIEW}), references=(), issues=())
    value.update(changes)
    return ProcessScan.model_validate(value)


class Trees:
    def __init__(self, *values: TargetSnapshot) -> None:
        self.values = iter(values)

    def snapshot(self, target: Path, deadline: float) -> TargetSnapshot:
        return next(self.values)


class Processes:
    def __init__(self, value: ProcessScan) -> None:
        self.value = value
        self.called = False

    def scan(self, target: TargetSnapshot, deadline: float) -> ProcessScan:
        self.called = True
        return self.value


def inspector(value: ProcessScan, *trees: TargetSnapshot, expected: str | None = "pid:[30]") -> NamespaceInspector:
    return NamespaceInspector(Trees(*(trees or (inventory(), inventory()))), Processes(value),
                              clock=lambda: 1.0, expected_pid_namespace=expected, budget_seconds=10)


class NegativeLsof:
    def inspect(self, target: Path) -> LsofObservation:
        return LsofObservation(1, "", "")


def test_replacement_during_empty_lsof_prevents_clear() -> None:
    current = inventory()

    class LiveTree:
        def snapshot(self, target: Path, deadline: float) -> TargetSnapshot:
            return current

    class Swap:
        def inspect(self, target: Path) -> LsofObservation:
            nonlocal current
            current = inventory(fingerprint="b" * 64)
            return LsofObservation(1, "", "")

    coverage = NamespaceInspector(LiveTree(), Processes(processes()), clock=lambda: 1.0,
                                  expected_pid_namespace="pid:[30]", budget_seconds=10)
    result = HandleScanner(Swap(), coverage).inspect(TARGET)
    assert result.status is HandleStatus.UNKNOWN
    assert result.namespace is not None and not result.namespace.target_stable


def test_complete_namespace_observation_is_target_aware() -> None:
    coverage = inspector(processes())
    scanner = HandleScanner(NegativeLsof(), coverage)
    assert scanner.inspect(TARGET).status is HandleStatus.CLEAR


def test_bind_alias_reference_is_in_use_even_when_lsof_finds_nothing() -> None:
    reference = HandleReference(kind="fd", pid=10, tid=10, location="/different-view/open-file")
    coverage = inspector(processes(references=(reference,)))
    assert HandleScanner(NegativeLsof(), coverage).inspect(TARGET).status is HandleStatus.IN_USE


@pytest.mark.parametrize("change", [
    {"issues": ("permission denied reading another thread's descriptors",)},
    {"after": frozenset()},
    {"pid_namespace_after": "pid:[31]"},
    {"pid_namespace_before": "pid:[31]", "pid_namespace_after": "pid:[31]"},
])
def test_partial_or_changed_scope_does_not_become_clear(change: dict) -> None:
    assert inspector(processes(**change)).inspect(TARGET).complete is False


def test_an_unchanged_root_inode_is_not_enough_when_the_tree_changes() -> None:
    first = inventory()
    second = first.model_copy(update={"fingerprint": "b" * 64})
    result = inspector(processes(), first, second).inspect(TARGET)
    assert result.complete is False
    assert "target changed during inspection" in result.issues


def test_target_cannot_be_substituted_by_the_inventory_adapter() -> None:
    with pytest.raises(ValueError, match="another path"):
        inspector(processes(), inventory(TARGET / "another")).inspect(TARGET)


def test_an_untrusted_pid_namespace_is_unknown_without_a_host_assertion() -> None:
    proc = Processes(processes())
    scanner = NamespaceInspector(Trees(), proc, clock=lambda: 1.0,
                                 expected_pid_namespace=None, budget_seconds=10)
    result = scanner.inspect(TARGET)
    assert result.complete is False
    assert proc.called is False
    assert result.issues == ("expected host PID namespace is not configured",)


def test_complete_flag_is_derived_from_required_evidence_not_a_mutable_override() -> None:
    result = inspector(processes()).inspect(TARGET)
    assert result.complete is True
    with pytest.raises(ValueError):
        NamespaceObservation.model_validate({**result.model_dump(), "complete": True})


def test_reused_pid_and_start_tick_with_a_different_proc_inode_is_not_the_same_thread() -> None:
    replacement = THREAD.model_copy(update={"proc_inode": 1001})
    result = inspector(processes(after=frozenset({replacement}))).inspect(TARGET)
    assert result.complete is False
    assert result.census_stable is False


def test_mountinfo_decodes_paths_and_uses_the_real_mount_id_not_a_text_prefix_guess() -> None:
    mounts = parse_mountinfo(
        "20 1 0:17 / /scratch rw - tmpfs tmpfs rw\n"
        "21 20 0:17 /original\\040tree /scratch/alias rw - tmpfs tmpfs rw\n"
    )
    roots = target_roots(PurePosixPath("/scratch/alias/sub"), 21, mounts)
    assert roots == (TargetRoot(major=0, minor=17, root=PurePosixPath("/original tree/sub"),
                               view=PurePosixPath("/scratch/alias/sub")),)
    assert references_target(MountRecord(mount_id=30, parent_id=1, major=0, minor=17,
                                        root=PurePosixPath("/original tree/sub/nested"),
                                        point=PurePosixPath("/unrelated/alias"), filesystem="tmpfs", options=()), roots)
    # The containing volume also exposes this bind-selected target at its original, different path.
    assert references_target(mounts[0], roots)


def test_an_identical_path_on_another_device_is_not_a_bind_alias() -> None:
    mount = parse_mountinfo("20 1 0:18 /work/tree /alias rw - tmpfs tmpfs rw\n")[0]
    assert not references_target(mount, inventory().roots)


@pytest.mark.parametrize("text", ["", "bad", "20 1 0:17 / /scratch rw", "20 1 bad / /scratch rw - tmpfs tmpfs rw",
                                  "20 1 0:17 /../outside /scratch rw - tmpfs tmpfs rw",
                                  "20 1 0:17 / /scratch rw - tmpfs tmpfs rw\n20 1 0:17 / /other rw - tmpfs tmpfs rw"])
def test_malformed_or_ambiguous_mountinfo_fails_explicitly(text: str) -> None:
    with pytest.raises(ValueError):
        parse_mountinfo(text)


def test_mount_identity_missing_from_the_namespace_is_an_error() -> None:
    mounts = parse_mountinfo("20 1 0:17 / /scratch rw - tmpfs tmpfs rw\n")
    with pytest.raises(ValueError, match="absent"):
        target_roots(PurePosixPath("/scratch/tree"), 99, mounts)


def test_nsfs_mount_roots_are_namespace_identities_not_absolute_file_paths() -> None:
    mounts = parse_mountinfo(
        "40 1 0:4 net:[80] /run/namespaces/network rw - nsfs nsfs rw\n"
        "41 1 0:4 mnt:[90] /run/namespaces/mount rw - nsfs nsfs rw\n"
    )
    assert pinned_mount_namespace(mounts[0]) is None
    assert pinned_mount_namespace(mounts[1]) == "mnt:[90]"


def test_an_untyped_namespace_file_mount_cannot_be_silently_ignored() -> None:
    mount = parse_mountinfo("40 1 0:4 / /run/namespaces/unknown rw - nsfs nsfs rw\n")[0]
    with pytest.raises(ValueError, match="does not reveal"):
        pinned_mount_namespace(mount)


@pytest.mark.parametrize("root,point", [("/work", "/alias"), ("/", "/other-volume-view")])
def test_a_bind_of_an_ancestor_exposes_the_target_at_another_alias(root: str, point: str) -> None:
    mount = parse_mountinfo(f"20 1 0:17 {root} {point} rw - tmpfs tmpfs rw\n")[0]
    assert references_target(mount, inventory().roots)


def test_the_ordinary_containing_mount_is_not_mistaken_for_an_additional_bind_alias() -> None:
    mount = parse_mountinfo("20 1 0:17 / / rw - tmpfs tmpfs rw\n")[0]
    assert not references_target(mount, inventory().roots)


def test_two_process_roots_in_one_mount_namespace_require_both_views() -> None:
    other = THREAD.model_copy(update={"tid": 11, "proc_inode": 1001, "root_mount_id": 11})
    census = frozenset({THREAD, other})
    missing = inspector(processes(before=census, after=census)).inspect(TARGET)
    assert missing.complete is False
    both = frozenset({VIEW, MountView(namespace="mnt:[50]", root_identity=ROOT, root_mount_id=11)})
    assert inspector(processes(before=census, after=census, mount_views=both)).inspect(TARGET).complete is True


@pytest.mark.parametrize("code,stdout", [(2, ""), (1, "contradictory"), (0, "")])
def test_a_procfs_positive_survives_an_independent_lsof_failure(code: int, stdout: str) -> None:
    class BrokenLsof:
        def inspect(self, target: Path) -> LsofObservation:
            return LsofObservation(code, stdout, "incomplete")

    ref = HandleReference(kind="fd", pid=10, tid=10, location="/alias/open")
    assert HandleScanner(BrokenLsof(), inspector(processes(references=(ref,)))).inspect(TARGET).status is HandleStatus.IN_USE


def test_a_procfs_positive_survives_a_missing_lsof_binary() -> None:
    class MissingLsof:
        def inspect(self, target: Path) -> LsofObservation:
            raise FileNotFoundError("lsof unavailable")

    ref = HandleReference(kind="fd", pid=10, tid=10, location="/alias/open")
    assert HandleScanner(MissingLsof(), inspector(processes(references=(ref,)))).inspect(TARGET).status is HandleStatus.IN_USE


def test_target_recheck_failure_retains_a_previously_observed_positive() -> None:
    class FailedRecheck:
        def __init__(self) -> None:
            self.calls = 0

        def snapshot(self, target: Path, deadline: float) -> TargetSnapshot:
            self.calls += 1
            if self.calls == 2:
                raise PermissionError("fixture denial")
            return inventory()

    ref = HandleReference(kind="fd", pid=10, tid=10, location="/observed/alias")
    coverage = NamespaceInspector(FailedRecheck(), Processes(processes(references=(ref,))), clock=lambda: 1.0,
                                  expected_pid_namespace="pid:[30]", budget_seconds=10)
    result = HandleScanner(NegativeLsof(), coverage).inspect(TARGET)
    assert result.status is HandleStatus.IN_USE
    assert result.namespace is not None
    assert result.namespace.complete is False
    assert "target inventory could not be rechecked" in result.namespace.issues


def test_expired_overall_budget_cannot_produce_clear() -> None:
    times = iter((1.0, 12.0))
    coverage = NamespaceInspector(Trees(inventory(), inventory()), Processes(processes()), clock=lambda: next(times),
                                  expected_pid_namespace="pid:[30]", budget_seconds=10)
    result = HandleScanner(NegativeLsof(), coverage).inspect(TARGET)
    assert result.status is HandleStatus.UNKNOWN
    assert result.namespace is not None
    assert "namespace inspection exceeded its observation budget" in result.namespace.issues


@pytest.mark.parametrize("changes", [{"mount_views": ()}, {"mount_namespaces": ()}, {"pid_namespace_after": None}])
def test_missing_required_observations_remain_unknown(changes: dict) -> None:
    assert HandleScanner(NegativeLsof(), inspector(processes(**changes))).inspect(TARGET).status is HandleStatus.UNKNOWN


@pytest.mark.parametrize("field", ["mount_namespace", "root_identity", "root_mount_id"])
def test_incomplete_userspace_thread_cannot_be_hidden_beside_a_complete_thread(field: str) -> None:
    incomplete = THREAD.model_copy(update={"tid": 11, "proc_inode": 1001, field: None})
    census = (THREAD, incomplete)
    result = inspector(processes(before=census, after=census)).inspect(TARGET)
    assert result.complete is False
    assert "a userspace thread lacks required namespace or process-root identity" in result.issues
