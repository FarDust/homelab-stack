import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from node_retention import cli
from node_retention.application.handle_scan import HandleScanner, HandleStatus, LsofObservation
from node_retention.domain.handles import FileIdentity, MountView, NamespaceObservation


class Runner:
    def __init__(self, observation: LsofObservation) -> None:
        self.observation = observation

    def inspect(self, path: Path) -> LsofObservation:
        return self.observation


class Coverage:
    def __init__(self, complete: bool) -> None:
        self.value = complete

    def inspect(self, path: Path, *, observe) -> NamespaceObservation:
        observe()
        view = MountView(namespace="mnt:[2]", root_identity=FileIdentity(major=0, minor=1, inode=1), root_mount_id=1)
        return NamespaceObservation(
            target=path, expected_pid_namespace="pid:[1]", observed_pid_namespace="pid:[1]",
            processes=1, threads=1, mount_namespaces=("mnt:[2]",), target_stable=True, census_stable=True,
            target_fingerprint_before="a" * 64, target_fingerprint_after="a" * 64,
            required_mount_views=frozenset({view}), observed_mount_views=frozenset({view}),
            references=(), issues=() if self.value else ("namespace scope is incomplete",),
        )


@pytest.mark.parametrize("warning", ["permission denied", "partial namespace warning"])
def test_lsof_exit_one_with_warning_is_unknown(warning: str) -> None:
    result = HandleScanner(Runner(LsofObservation(1, "", warning)), Coverage(True)).inspect(Path.cwd())
    assert result.status is HandleStatus.UNKNOWN


def test_empty_result_needs_independent_namespace_coverage() -> None:
    observation = LsofObservation(1, "", "")
    assert HandleScanner(Runner(observation), Coverage(False)).inspect(Path.cwd()).status is HandleStatus.UNKNOWN
    assert HandleScanner(Runner(observation), Coverage(True)).inspect(Path.cwd()).status is HandleStatus.CLEAR


def test_observed_handle_refuses_even_without_namespace_proof() -> None:
    result = HandleScanner(Runner(LsofObservation(0, "p123\nf4\nn/tmp/job/file\n", "")), Coverage(False))
    assert result.inspect(Path.cwd()).status is HandleStatus.IN_USE


@pytest.mark.parametrize("code", [0, 1, 2, 124])
def test_complete_lsof_positive_survives_a_simultaneous_error(code: int) -> None:
    scanner = HandleScanner(Runner(LsofObservation(code, "p123\nf4\nn/target/file\n", "incomplete")), Coverage(True))
    result = scanner.inspect(Path.cwd())
    assert result.status is HandleStatus.IN_USE
    assert result.lsof_references[0].pid == 123
    assert result.lsof_references[0].name == "/target/file"


@pytest.mark.parametrize("text", ["p123\nn/target/file\n", "p123\nfNOFD\nn/target/file\n",
                                 "p0\nf4\nn/target/file\n", "p123\nf4\nn/target/partial", "garbage\n"])
def test_malformed_or_partial_fields_are_not_positive(text: str) -> None:
    result = HandleScanner(Runner(LsofObservation(0, text, "")), Coverage(True)).inspect(Path.cwd())
    assert result.status is HandleStatus.UNKNOWN
    assert result.lsof_references == ()


def test_timeout_preserves_complete_positive_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    from node_retention.adapters.lsof_scan import LsofCommand

    def expired(*args: object, **kwargs: object) -> None:
        raise subprocess.TimeoutExpired("lsof", 30, output=b"p123\nf4\nn/target/file\nf5\nn/partial")

    monkeypatch.setattr("node_retention.adapters.lsof_scan.subprocess.run", expired)
    result = HandleScanner(LsofCommand(), Coverage(True)).inspect(Path.cwd())
    assert result.status is HandleStatus.IN_USE
    assert len(result.lsof_references) == 1


def test_normal_lsof_decoding_preserves_positives_with_non_utf8_names(monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    from node_retention.adapters.lsof_scan import LsofCommand

    def completed(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        assert kwargs["encoding"] == "utf-8"
        assert kwargs["errors"] == "surrogateescape"
        output = b"p123\nf4\nn/target/valid\nf5\nn/target/invalid-\xff\n".decode("utf-8", errors="surrogateescape")
        return subprocess.CompletedProcess(command, 2, stdout=output, stderr="incomplete")

    monkeypatch.setattr("node_retention.adapters.lsof_scan.subprocess.run", completed)
    result = HandleScanner(LsofCommand(), Coverage(True)).inspect(Path.cwd())
    assert result.status is HandleStatus.IN_USE
    assert len(result.lsof_references) == 2
    assert result.lsof_references[0].name == "/target/valid"
    assert result.lsof_references[1].name.endswith("\udcff")


@pytest.mark.parametrize("observation", [LsofObservation(0, "", ""), LsofObservation(2, "", ""),
                                          LsofObservation(1, "unexpected output", "")])
def test_failed_or_contradictory_scan_is_unknown(observation: LsofObservation) -> None:
    assert HandleScanner(Runner(observation), Coverage(True)).inspect(Path.cwd()).status is HandleStatus.UNKNOWN


def test_cli_returns_unknown_without_trusted_namespace_coverage(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "LsofCommand", lambda: Runner(LsofObservation(1, "", "")))
    result = CliRunner().invoke(cli.app, ["inspect-handles", str(Path.cwd())])
    assert result.exit_code == 2
    assert json.loads(result.stdout)["status"] == "unknown"


def test_cli_does_not_treat_lsof_warning_with_exit_one_as_clear(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "LsofCommand", lambda: Runner(LsofObservation(1, "", "permission warning")))
    result = CliRunner().invoke(cli.app, ["inspect-handles", str(Path.cwd())])
    assert result.exit_code == 2
    assert json.loads(result.stdout)["status"] == "unknown"
