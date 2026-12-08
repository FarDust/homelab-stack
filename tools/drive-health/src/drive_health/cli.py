"""Composition root and commands. JSON on stdout, diagnostics on stderr."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import typer
from rich.console import Console

from drive_health.adapters import platform
from drive_health.adapters.publishers import LocalTextfile, WslTextfile
from drive_health.adapters.smartctl_cli import SmartctlSource
from drive_health.application.collect import Collection, Collector
from drive_health.config import Settings
from drive_health.domain.assessment import assess
from drive_health.domain.models import DriveHealthError
from drive_health.domain.ratings import load_ratings

app = typer.Typer(add_completion=False, no_args_is_help=True)
errors = Console(stderr=True)
EnvFile = typer.Option(None, "--env-file", help="File with DRIVE_HEALTH_* settings.")


def _settings(env_file: Path | None) -> Settings:
    if env_file is not None and not env_file.is_file():
        raise DriveHealthError(f"env file {env_file} does not exist")
    return Settings(_env_file=env_file)


def _collector(settings: Settings) -> Collector:
    windows = sys.platform == "win32"
    return Collector(
        source=SmartctlSource(settings.smartctl, settings.timeout_s),
        ratings=load_ratings(),
        clock=time.time,
        windows=windows,
        nvme_namespaces=platform.nvme_namespaces(),
        exclude=frozenset(settings.exclude),
        io_counters=platform.windows_io_counters if windows else None,
    )


def _report(collection: Collection) -> None:
    for drive in collection.drives:
        verdict = assess(drive)
        typer.echo(
            json.dumps(
                {
                    "device": drive.device,
                    "model": drive.model,
                    "media": drive.media,
                    "status": verdict.status.name,
                    "issues": verdict.issues,
                }
            )
        )
    for device in collection.asleep:
        errors.print(f"{device}: in standby, left asleep", markup=False)
    for failure in collection.failures:
        errors.print(f"{failure.device}: {failure.reason}", markup=False)


@app.command()
def show(env_file: Path | None = EnvFile) -> None:
    """Read every drive and print one JSON line per drive; publish nothing."""
    try:
        collection = _collector(_settings(env_file)).collect()
    except DriveHealthError as exc:
        errors.print(f"drive-health: {exc}", markup=False)
        raise typer.Exit(1) from exc
    _report(collection)
    raise typer.Exit(1 if collection.failures else 0)


@app.command()
def publish(env_file: Path | None = EnvFile) -> None:
    """Write the node-exporter textfile. Exit 1 when a drive or the write failed."""
    try:
        settings = _settings(env_file)
        publisher = (
            WslTextfile(settings.wsl_distro, settings.textfile, settings.timeout_s)
            if settings.wsl_distro
            else LocalTextfile(Path(settings.textfile))
        )
        collection = _collector(settings).publish(settings.host, publisher)
    except DriveHealthError as exc:
        errors.print(f"drive-health: {exc}", markup=False)
        raise typer.Exit(1) from exc
    _report(collection)
    if isinstance(publisher, WslTextfile) and publisher.skipped:
        errors.print("WSL distro not running; nothing published", markup=False)
    raise typer.Exit(1 if collection.failures else 0)
