"""Grafana downloads its plugins into the container layer at every start, so the list stays small and pinned."""

from __future__ import annotations

import re
from pathlib import Path

ENV = Path(__file__).parents[2] / "stacks/main/configs/grafana/config.monitoring"


def test_plugins_are_pinned_and_leave_rendering_to_its_service() -> None:
    lines = [line for line in ENV.read_text(encoding="utf-8").splitlines() if line and not line.startswith("#")]
    values = dict(line.split("=", 1) for line in lines)
    assert "GF_INSTALL_PLUGINS" not in values
    plugins = values["GF_PLUGINS_PREINSTALL_SYNC"].split(",")
    assert all(re.fullmatch(r"[a-z0-9-]+@\d+\.\d+\.\d+", plugin) for plugin in plugins)
    assert not any(plugin.startswith("grafana-image-renderer") for plugin in plugins)
