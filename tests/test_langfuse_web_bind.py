"""Langfuse web answers on every network; as decided in docs/adr/langfuse_web_bind_adr.md."""

from __future__ import annotations

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
SERVICES = yaml.safe_load((ROOT / "stacks/llms/monitoring.yml").read_text(encoding="utf-8"))["services"]


def test_web_listens_on_every_address() -> None:
    assert SERVICES["langfuse-web"]["environment"]["HOSTNAME"] == "0.0.0.0"


def test_web_and_worker_pin_the_same_version() -> None:
    versions = set()
    for name in ("langfuse-web", "langfuse-worker"):
        match = re.fullmatch(r".+:(\d+\.\d+\.\d+)@sha256:[0-9a-f]{64}", SERVICES[name]["image"])
        assert match, name
        versions.add(match[1])
    assert len(versions) == 1


def test_langfuse_stays_off_ephemeral_nodes() -> None:
    for name in ("langfuse-web", "langfuse-worker"):
        assert "node.labels.node.ephemeral != true" in SERVICES[name]["deploy"]["placement"]["constraints"], name
