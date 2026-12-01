import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from node_retention import cli
from node_retention.application.handle_scan import HandleScanner, HandleStatus, LsofObservation


class Runner:
    def __init__(self, observation: LsofObservation) -> None:
        self.observation = observation

    def inspect(self, path: Path) -> LsofObservation:
        return self.observation


class Coverage:
    def __init__(self, complete: bool) -> None:
        self.value = complete

    def complete(self) -> bool:
        return self.value


@pytest.mark.parametrize("warning", ["permission denied", "partial namespace warning"])
def test_lsof_exit_one_with_warning_is_unknown(warning: str) -> None:
    result = HandleScanner(Runner(LsofObservation(1, "", warning)), Coverage(True)).inspect(Path.cwd())
    assert result.status is HandleStatus.UNKNOWN


def test_empty_result_needs_independent_namespace_coverage() -> None:
    observation = LsofObservation(1, "", "")
    assert HandleScanner(Runner(observation), Coverage(False)).inspect(Path.cwd()).status is HandleStatus.UNKNOWN
    assert HandleScanner(Runner(observation), Coverage(True)).inspect(Path.cwd()).status is HandleStatus.CLEAR


def test_observed_handle_refuses_even_without_namespace_proof() -> None:
    result = HandleScanner(Runner(LsofObservation(0, "p123\nn/tmp/job/file\n", "")), Coverage(False))
    assert result.inspect(Path.cwd()).status is HandleStatus.IN_USE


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
