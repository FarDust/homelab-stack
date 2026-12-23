"""CLI: `check` runs one guard pass, `sample` prints the current readings, `publish-headroom` writes the commit-headroom
textfile into the WSL guest. JSON on stdout, diagnostics on stderr."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Annotated

import typer
from pydantic import ValidationError
from rich.console import Console

from memory_guard import __version__
from memory_guard.adapters.windows_probe import WindowsMemoryProbe
from memory_guard.composition import build_check, build_publish_headroom, build_publish_volumes
from memory_guard.config import Settings
from memory_guard.domain.errors import GuardError, PublishError
from memory_guard.domain.headroom import TEXTFILE_PATH, PublishStatus
from memory_guard.domain.volumes import VOLUMES_TEXTFILE_PATH, VolumesStatus

app = typer.Typer(add_completion=False, no_args_is_help=True, help=__doc__)
err = Console(stderr=True)

EnvFile = Annotated[
    Path | None, typer.Option("--env-file", help="Env file with MEMORY_GUARD_* settings.", exists=True, dir_okay=False)
]


def _settings(env_file: Path | None, **overrides: object) -> Settings:
    try:
        base = Settings(_env_file=env_file) if env_file else Settings()  # type: ignore[call-arg]
        return Settings.model_validate({**base.model_dump(), **{k: v for k, v in overrides.items() if v is not None}})
    except ValidationError as exc:
        err.print(f"[red]configuration invalid[/red]: {exc}")
        raise typer.Exit(2) from exc


@app.command()
def check(
    env_file: EnvFile = None,
    min_free_virtual_gb: Annotated[float | None, typer.Option(help="Override, for forced-threshold tests.")] = None,
    min_free_ram_gb: Annotated[float | None, typer.Option(help="Override, for forced-threshold tests.")] = None,
    max_nonpaged_pct: Annotated[float | None, typer.Option(help="Override, for forced-threshold tests.")] = None,
    state_dir: Annotated[Path | None, typer.Option(help="Override, to keep a test apart from the real state.")] = None,
    reclaim_enabled: Annotated[bool | None, typer.Option(help="Override the WSL cache-drop kill switch.")] = None,
) -> None:
    """Sample memory, alert on sustained pressure, announce recovery. Exit 1 on any failure."""
    settings = _settings(
        env_file,
        min_free_virtual_gb=min_free_virtual_gb,
        min_free_ram_gb=min_free_ram_gb,
        max_nonpaged_pct=max_nonpaged_pct,
        state_dir=state_dir,
        reclaim_enabled=reclaim_enabled,
    )
    try:
        result = build_check(settings)()
    except GuardError as exc:
        err.print(f"[red]memory-guard check failed[/red]: {type(exc).__name__}: {exc}")
        raise typer.Exit(1) from exc
    s = result.sample
    row = {
        "free_virtual": s.free_virtual,
        "free_ram": s.free_ram,
        "nonpaged_pool": s.nonpaged_pool,
        "physical_total": s.physical_total,
        "alerted": [c.value for c in result.alerted],
        "recovered": [c.value for c in result.recovered],
        "reclaim": result.reclaim.summary() if result.reclaim else None,
    }
    sys.stdout.write(json.dumps(row) + "\n")


@app.command()
def sample() -> None:
    """Print the current readings; sends nothing."""
    try:
        s = WindowsMemoryProbe().sample()
    except GuardError as exc:
        err.print(f"[red]memory-guard sample failed[/red]: {type(exc).__name__}: {exc}")
        raise typer.Exit(1) from exc
    row = {
        "commit_used": s.commit_used,
        "commit_limit": s.commit_limit,
        "free_ram": s.free_ram,
        "nonpaged_pool": s.nonpaged_pool,
        "physical_total": s.physical_total,
    }
    sys.stdout.write(json.dumps(row) + "\n")


@app.command("publish-headroom")
def publish_headroom(env_file: EnvFile = None) -> None:
    """Publish Windows commit headroom and fixed-volume free space as node-exporter textfiles in the running WSL guest.
    Never starts WSL. The two textfiles are independent: one failing does not skip the other; any failure exits 1."""
    settings = _settings(env_file)
    failed = False
    try:
        row = _headroom_row(settings)
    except GuardError as exc:
        sys.stderr.write(f"memory-guard publish-headroom failed: {type(exc).__name__}: {exc}\n")
        row, failed = {"status": "failed", "error": type(exc).__name__}, True
    try:
        row["volumes"] = _volumes_row(settings)
    except GuardError as exc:
        sys.stderr.write(f"memory-guard publish volumes failed: {type(exc).__name__}: {exc}\n")
        row["volumes"], failed = {"status": "failed", "error": type(exc).__name__}, True
    sys.stdout.write(json.dumps(row) + "\n")
    if failed:
        raise typer.Exit(1)


def _volumes_row(settings: Settings) -> dict[str, object]:
    outcome = build_publish_volumes(settings)()
    if outcome.status is VolumesStatus.DISABLED:
        return {"status": outcome.status.value, "message": "disabled (MEMORY_GUARD_VOLUMES_PUBLISH_ENABLED=false)"}
    if outcome.status is VolumesStatus.DISTRO_NOT_RUNNING:
        return {"status": outcome.status.value, "message": f"distro {settings.wsl_distro!r} not running"}
    if outcome.scan is None:
        raise PublishError("published volumes outcome carries no scan")
    return {
        "status": outcome.status.value,
        "path": VOLUMES_TEXTFILE_PATH,
        "free_bytes": {r.volume: r.free_bytes for r in outcome.scan.readings},
        "unreadable": {u.volume: u.reason for u in outcome.scan.unreadable},
    }


def _headroom_row(settings: Settings) -> dict[str, object]:
    outcome = build_publish_headroom(settings)()
    if outcome.status is PublishStatus.DISABLED:
        row: dict[str, object] = {
            "status": outcome.status.value,
            "message": "headroom publish disabled (MEMORY_GUARD_HEADROOM_PUBLISH_ENABLED=false)",
        }
    elif outcome.status is PublishStatus.DISTRO_NOT_RUNNING:
        row = {"status": outcome.status.value, "message": f"distro {settings.wsl_distro!r} not running, not published"}
    elif outcome.reading is None:
        raise PublishError("published headroom outcome carries no reading")
    else:
        row = {
            "status": outcome.status.value,
            "path": TEXTFILE_PATH,
            "commit_headroom_bytes": outcome.reading.headroom_bytes,
            "sampled_at": outcome.reading.sampled_at_unix,
        }
    return row


@app.command()
def version() -> None:
    sys.stdout.write(__version__ + "\n")
