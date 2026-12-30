"""Two runs that publish the same metric file at the same time both finish."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from node_retention.adapters import textfile
from node_retention.adapters.textfile import TextfilePublisher


def test_a_second_writer_does_not_take_the_file_of_the_first(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    publisher = TextfilePublisher(tmp_path, "busybox")
    real = Path.replace
    nested: list[bool] = []

    def replace(self: Path, target: Path) -> Path:
        if not nested:
            nested.append(True)
            publisher.publish("m.prom", "second 1\n")
        return real(self, target)

    monkeypatch.setattr(Path, "replace", replace)
    publisher.publish("m.prom", "first 1\n")
    assert (tmp_path / "m.prom").read_text(encoding="utf-8") == "first 1\n"
    assert [path.name for path in tmp_path.iterdir()] == ["m.prom"]
    assert (tmp_path / "m.prom").stat().st_mode & 0o777 == 0o644


def test_a_failed_write_leaves_no_temporary_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def fail(self: Path, target: Path) -> Path:
        raise OSError("disk error")

    monkeypatch.setattr(Path, "replace", fail)
    with pytest.raises(OSError, match="disk error"):
        TextfilePublisher(tmp_path, "busybox").publish("m.prom", "x 1\n")
    assert list(tmp_path.iterdir()) == []


def test_each_helper_container_writes_its_own_temporary_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    scripts: list[str] = []

    def run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        scripts.append(args[-1])
        (tmp_path / "m.prom").touch()
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(textfile.os, "access", lambda *args: False)
    monkeypatch.setattr(textfile.subprocess, "run", run)
    for _ in range(2):
        TextfilePublisher(tmp_path, "busybox").publish("m.prom", "x 1\n")
    assert scripts[0] != scripts[1]
