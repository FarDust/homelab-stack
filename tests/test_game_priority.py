"""Contract of host-config/game-priority (docs/adr/minecraft_cpu_weight_adr.md)."""

import runpy
import sys
import types
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / "host-config/game-priority/game_priority.py"


class Container:
    def __init__(self, shares: int, honours_update: bool = True) -> None:
        self.name = "game"
        self.attrs = {"HostConfig": {"CpuShares": shares}}
        self.updates: list[int] = []
        self.honours_update = honours_update

    def update(self, cpu_shares: int) -> None:
        self.updates.append(cpu_shares)
        if self.honours_update:
            self.attrs = {"HostConfig": {"CpuShares": cpu_shares}}

    def reload(self) -> None:
        return None


def load(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setitem(sys.modules, "docker", types.ModuleType("docker"))
    return runpy.run_path(str(SCRIPT))


def client_for(container: Container, seen: dict):
    def listing(filters):
        seen.update(filters)
        return [container]

    return types.SimpleNamespace(containers=types.SimpleNamespace(list=listing))


def test_raises_only_labelled_servers_and_is_idempotent(monkeypatch: pytest.MonkeyPatch) -> None:
    module, container, seen = load(monkeypatch), Container(0), {}
    assert module["apply"](client_for(container, seen)) == ["game"]
    assert module["apply"](client_for(container, seen)) == []
    assert container.updates == [4096]
    assert seen["label"] == ["Service=Pterodactyl", "ContainerType=server_process"]


def test_an_update_that_does_not_stick_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    module = load(monkeypatch)
    with pytest.raises(RuntimeError, match="expected 4096"):
        module["apply"](client_for(Container(0, honours_update=False), {}))
