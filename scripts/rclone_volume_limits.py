#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["typer>=0.15", "rich>=13", "pydantic>=2.10", "httpx>=0.28"]
# ///
"""Compare the options Docker records for rclone volumes with the options the rclone plugin applies.

The plugin ignores a create request for a volume it already knows, so `docker volume inspect` can show limits that no
mount uses. Run as root on the node that holds the mounts. Decision record: docs/adr/rclone_cache_disk_budget_adr.md.

Commands: `check` exits 1 on any difference; `publish` writes the result for node-exporter; `release` drops the plugin's leftover mount references of one volume so that
Docker can remove it. `release` refuses while a container uses the volume or a cached file still waits for upload.
"""

import json
import os
import subprocess
import time
from pathlib import Path
from typing import Annotated

import httpx
import typer
from pydantic import BaseModel, Field, TypeAdapter
from rich.console import Console

CACHE_DIR = Path("/var/lib/docker-plugins/rclone/cache")
SOCKETS = Path("/run/docker/plugins")
TEXTFILE = Path("/var/lib/node_exporter/textfile_collector/rclone_volume_limits.prom")
app = typer.Typer(no_args_is_help=True, add_completion=False)
console = Console(soft_wrap=True)


class PluginVolume(BaseModel):
    """One volume in the plugin's state file."""

    name: str
    fs: str = ""
    options: dict[str, str] = Field(default_factory=dict)
    mounts: list[str] | None = None


class DockerVolume(BaseModel):
    """One volume as Docker records it."""

    name: str = Field(alias="Name")
    driver: str = Field(alias="Driver")
    options: dict[str, str] | None = Field(alias="Options")


def cache_options(options: dict[str, str]) -> dict[str, str]:
    """The VFS cache options, with rclone's two spellings reduced to one."""
    named = {key.replace("-", "_"): value for key, value in options.items()}
    return {key: value for key, value in named.items() if key.startswith("vfs_cache")}


def differences(docker: list[DockerVolume], plugin: list[PluginVolume]) -> dict[str, str]:
    """Every rclone volume whose cache options differ between Docker and the plugin, with the difference."""
    applied = {volume.name: cache_options(volume.options) for volume in plugin}
    problems = {}
    for volume in docker:
        if not volume.driver.startswith("rclone"):
            continue
        recorded = cache_options(volume.options or {})
        if volume.name not in applied:
            problems[volume.name] = "unknown to the plugin"
        elif applied[volume.name] != recorded:
            problems[volume.name] = f"Docker records {recorded}, the plugin applies {applied[volume.name]}"
    return problems


def pending_uploads(meta_root: Path) -> list[Path]:
    """Cached files under `meta_root` that rclone has not uploaded yet; fails when that cannot be read."""
    if not meta_root.is_dir():
        raise RuntimeError(f"no cache metadata at {meta_root}, so pending uploads are unknown")
    pending = []
    for path in sorted(item for item in meta_root.rglob("*") if item.is_file()):
        try:
            dirty = json.loads(path.read_text(encoding="utf-8"))["Dirty"]
        except (ValueError, KeyError) as error:
            raise RuntimeError(f"unreadable cache metadata {path}, so its upload state is unknown") from error
        if dirty:
            pending.append(path)
    return pending


def read_plugin(cache_dir: Path) -> list[PluginVolume]:
    """The volumes in the plugin's state file."""
    return TypeAdapter(list[PluginVolume]).validate_json((cache_dir / "docker-plugin.state").read_bytes())


def unmount(client: httpx.Client, name: str, mount: str) -> None:
    """Ask the plugin to drop one mount reference."""
    answer = client.post("/VolumeDriver.Unmount", json={"Name": name, "ID": mount})
    error = answer.json().get("Err")
    if error or answer.is_error:
        raise RuntimeError(f"the plugin refused to release {name} (HTTP {answer.status_code}): {error}")


def plugin_client() -> httpx.Client:
    """A client for the node's one rclone plugin socket."""
    sockets = list(SOCKETS.glob("*/rclone.sock"))
    if len(sockets) != 1:
        raise RuntimeError(f"expected one rclone plugin socket, found {len(sockets)}")
    return httpx.Client(transport=httpx.HTTPTransport(uds=str(sockets[0])), base_url="http://plugin", timeout=60)


def docker(*args: str) -> str:
    """Run one Docker command and return its output."""
    return subprocess.run(["docker", *args], check=True, capture_output=True, text=True, timeout=60).stdout


def compare(cache_dir: Path) -> dict[str, str]:
    """The differences on this node now; fails when Docker leaves out volumes the plugin still has."""
    names = docker("volume", "ls", "--quiet").split()
    volumes = TypeAdapter(list[DockerVolume]).validate_json(docker("volume", "inspect", *names)) if names else []
    plugin = read_plugin(cache_dir)
    missing = {volume.name for volume in plugin} - {volume.name for volume in volumes}
    if missing:
        raise RuntimeError(f"Docker does not list {', '.join(sorted(missing))}; is the rclone plugin enabled?")
    return differences(volumes, plugin)


def metrics(problems: dict[str, str], checked_at: float) -> str:
    """The result in the Prometheus text format."""
    lines = [
        "# HELP rclone_volume_limits_mismatch An rclone volume whose recorded cache options the plugin does not apply.",
        "# TYPE rclone_volume_limits_mismatch gauge",
        *(f'rclone_volume_limits_mismatch{{volume="{name}"}} 1' for name in sorted(problems)),
        "# HELP rclone_volume_limits_last_check_timestamp_seconds Time of the last completed check.",
        "# TYPE rclone_volume_limits_last_check_timestamp_seconds gauge",
        f"rclone_volume_limits_last_check_timestamp_seconds {checked_at:.0f}",
    ]
    return "\n".join(lines) + "\n"


@app.command()
def publish(cache_dir: Path = CACHE_DIR, textfile: Path = TEXTFILE) -> None:
    """Write the differences as metrics; a failed check leaves the old file, which the stale alert reports."""
    text = metrics(compare(cache_dir), time.time())
    partial = textfile.with_suffix(".tmp")
    partial.write_text(text, encoding="utf-8")
    partial.chmod(0o644)
    os.replace(partial, textfile)


@app.command()
def check(cache_dir: Path = CACHE_DIR) -> None:
    """Fail when a volume's recorded cache options are not the ones the plugin applies."""
    problems = compare(cache_dir)
    for name, problem in problems.items():
        console.print(f"{name}: {problem}", markup=False)
    if problems:
        raise typer.Exit(1)
    console.print("Docker and the rclone plugin agree on the cache options of every rclone volume")


@app.command()
def release(name: Annotated[str, typer.Argument(help="Docker volume name")], cache_dir: Path = CACHE_DIR) -> None:
    """Drop the leftover mount references of a volume that no container uses."""
    users = docker("ps", "--all", "--filter", f"volume={name}", "--format", "{{.Names}} ({{.State}})").splitlines()
    if users:
        console.print(f"{name} is still used by: {', '.join(users)}", markup=False)
        raise typer.Exit(1)
    volume = next((item for item in read_plugin(cache_dir) if item.name == name), None)
    if volume is None:
        console.print(f"the plugin does not know {name}", markup=False)
        raise typer.Exit(1)
    remote = volume.fs or volume.options["remote"]
    pending = pending_uploads(cache_dir / "vfsMeta" / remote.replace(":", "/", 1))
    if pending:
        console.print(f"{len(pending)} files still wait for upload, first: {pending[0]}", markup=False)
        raise typer.Exit(1)
    with plugin_client() as client:
        for mount in volume.mounts or []:
            unmount(client, name, mount)
    left = next(item for item in read_plugin(cache_dir) if item.name == name).mounts or []
    if left:
        console.print(f"{len(left)} mount references are left on {name}", markup=False)
        raise typer.Exit(1)
    console.print(f"released {len(volume.mounts or [])} mount references of {name}", markup=False)


if __name__ == "__main__":
    app()
