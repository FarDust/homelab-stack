"""Disposable native fixture: util-linux owns namespace creation; this child only mounts its fixture."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import typer
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict
from rich.console import Console

app = typer.Typer(add_completion=False)


class FixtureSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="NODE_RETENTION_FIXTURE_", extra="ignore")
    target: Path
    alias: Path
    parent_namespace: str = Field(pattern=r"^mnt:\[\d+\]$")


@app.command()
def run(target: Path, alias: Path, parent_namespace: str) -> None:
    settings = FixtureSettings(target=target, alias=alias, parent_namespace=parent_namespace)
    namespace = os.readlink("/proc/self/ns/mnt")
    if namespace == settings.parent_namespace:
        raise RuntimeError("fixture mount requires a distinct private mount namespace")
    for path in (settings.target, settings.alias):
        if not path.is_absolute() or path.resolve(strict=True) != path or path.stat().st_uid != os.getuid():
            raise ValueError("fixture directories must be owned, absolute and reached without symlinks")
    if any(settings.alias.iterdir()):
        raise ValueError("fixture mount point must be empty")
    result = subprocess.run(["mount", "--bind", str(settings.target), str(settings.alias)],
                            text=True, capture_output=True, timeout=5, check=False)
    if result.returncode != 0:
        Console(stderr=True).print(f"fixture bind mount failed: exit={result.returncode}; {result.stderr.strip()}")
        raise typer.Exit(1)
    print(json.dumps({"pid": os.getpid(), "namespace": namespace}), flush=True)
    if sys.stdin.readline() != "\n":
        raise RuntimeError("fixture release acknowledgement is missing")
    # Namespace lifetime, including the orphan-pin test, is owned by util-linux and the parent's fd context.


if __name__ == "__main__":
    app()
