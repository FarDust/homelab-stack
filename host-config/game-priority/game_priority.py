#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["docker>=7,<8"]
# ///
"""Keep game server containers above test containers on CPU. As decided in docs/adr/minecraft_cpu_weight_adr.md."""

from __future__ import annotations

import docker

LABELS = ["Service=Pterodactyl", "ContainerType=server_process"]
CPU_SHARES = 4096


def apply(client, shares: int = CPU_SHARES) -> list[str]:
    """Set the CPU shares of every running game server that differs; return the names changed."""
    changed = []
    for container in client.containers.list(filters={"label": LABELS}):
        if container.attrs["HostConfig"]["CpuShares"] != shares:
            container.update(cpu_shares=shares)
            container.reload()
            actual = container.attrs["HostConfig"]["CpuShares"]
            if actual != shares:
                raise RuntimeError(f"{container.name}: CPU shares are {actual} after update, expected {shares}")
            changed.append(container.name)
    return changed


if __name__ == "__main__":
    for name in apply(docker.from_env()):
        print(f"{name}: CPU shares set to {CPU_SHARES}")
