"""The host tool moves the token without printing it and undoes itself when the service does not start."""

from __future__ import annotations

import importlib.util
import os
import signal
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest

SOURCE = Path(__file__).resolve().parents[1] / "host-config/cloudflared/token_to_file.py"
SPEC = importlib.util.spec_from_file_location("token_to_file", SOURCE)
assert SPEC is not None and SPEC.loader is not None
tool = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(tool)

VALUE = "invented-value-for-this-test"
UNIT = "[Service]\nType=notify\nExecStart=/usr/bin/cloudflared --no-autoupdate tunnel run --token{}\nRestart=on-failure\n"


@pytest.fixture
def unit(tmp_path: Path) -> Path:
    path = tmp_path / "cloudflared.service"
    path.write_text(UNIT.format(f" {VALUE}"), encoding="utf-8")
    return path


def test_the_token_moves_to_a_private_file(unit: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    calls: list[tuple[str, ...]] = []
    token_file = tmp_path / "etc" / "tunnel_token"
    saved = tool.move(unit, token_file, lambda *args: calls.append(args))
    assert unit.read_text(encoding="utf-8") == UNIT.format(f"-file {token_file.as_posix()}")
    assert token_file.read_text(encoding="utf-8") == VALUE
    assert saved.read_text(encoding="utf-8") == UNIT.format(f" {VALUE}")
    assert calls == [("daemon-reload",), ("restart", "cloudflared"), ("is-active", "--quiet", "cloudflared")]
    assert VALUE not in "".join(capsys.readouterr())
    if os.name == "posix":
        assert {token_file.stat().st_mode & 0o777, saved.stat().st_mode & 0o777} == {0o600}


@pytest.fixture(autouse=True)
def signals() -> Iterator[None]:
    names = [n for n in ("SIGINT", "SIGTERM", "SIGHUP") if hasattr(signal, n)]
    before = {name: signal.getsignal(getattr(signal, name)) for name in names}
    yield
    for name, handler in before.items():
        signal.signal(getattr(signal, name), handler)


@pytest.mark.parametrize("failure", [subprocess.CalledProcessError(1, "systemctl"), KeyboardInterrupt("signal 1")])
def test_a_restart_that_fails_or_is_interrupted_brings_the_old_unit_back(
    unit: Path, tmp_path: Path, failure: BaseException
) -> None:
    calls: list[tuple[str, ...]] = []

    def run(*args: str) -> None:
        calls.append(args)
        if calls.count(("restart", "cloudflared")) == 1 and args[0] == "restart":
            raise failure

    with pytest.raises(tool.MoveError, match="old unit is active again") as caught:
        tool.move(unit, tmp_path / "etc" / "tunnel_token", run)
    assert unit.read_text(encoding="utf-8") == UNIT.format(f" {VALUE}")
    assert calls[-2:] == [("daemon-reload",), ("restart", "cloudflared")]
    assert VALUE not in str(caught.value)


def test_a_rollback_that_fails_says_what_to_run(unit: Path, tmp_path: Path) -> None:
    def run(*args: str) -> None:
        if args[0] == "restart":
            raise subprocess.CalledProcessError(1, "systemctl")

    with pytest.raises(tool.MoveError, match="systemctl restart cloudflared") as caught:
        tool.move(unit, tmp_path / "etc" / "tunnel_token", run)
    assert unit.read_text(encoding="utf-8") == UNIT.format(f" {VALUE}")
    assert VALUE not in str(caught.value)


@pytest.mark.parametrize(
    "text",
    [
        UNIT.format("-file /etc/cloudflared/tunnel_token"),
        UNIT.format(" a") + UNIT.format(" b"),
        UNIT.format(" a").replace("notify", "simple"),
        UNIT.format(" abc+def"),
    ],
)
def test_an_unexpected_unit_is_left_alone(unit: Path, tmp_path: Path, text: str) -> None:
    unit.write_text(text, encoding="utf-8")
    with pytest.raises(tool.MoveError, match="nothing was changed"):
        tool.move(unit, tmp_path / "etc" / "tunnel_token", lambda *args: pytest.fail("no command may run"))
    assert unit.read_text(encoding="utf-8") == text and not (tmp_path / "etc").exists()


def test_a_different_token_in_the_file_is_never_replaced(unit: Path, tmp_path: Path) -> None:
    token_file = tmp_path / "tunnel_token"
    token_file.write_text("another", encoding="utf-8")
    with pytest.raises(tool.MoveError, match="other content"):
        tool.move(unit, token_file, lambda *args: pytest.fail("no command may run"))
    assert token_file.read_text(encoding="utf-8") == "another"
