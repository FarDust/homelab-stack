"""Manager-local composition root and typed runtime settings."""

from pathlib import Path
from time import time

import typer
from docker import APIClient
from docker.errors import DockerException
from pydantic import PositiveInt, ValidationError, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from rich.console import Console

from swarm_replica_probe.adapters.docker_engine import DockerEngine, DockerSnapshotError
from swarm_replica_probe.adapters.textfile import TextfilePublisher
from swarm_replica_probe.application.probe import run_once

app = typer.Typer(no_args_is_help=True)
console = Console(stderr=True)
LOCAL_DOCKER_SOCKET = "unix:///var/run/docker.sock"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SWARM_REPLICA_PROBE_")
    output: Path = Path("/var/lib/node_exporter/textfile_collector/swarm_replicas.prom")
    docker_timeout_seconds: PositiveInt = 5

    @field_validator("output")
    @classmethod
    def require_prom_suffix(cls, value: Path) -> Path:
        if value.suffix != ".prom":
            raise ValueError("Node Exporter reads files with a .prom suffix")
        return value


@app.callback()
def main() -> None:
    """Report confirmed replica counts through the local Node Exporter."""


@app.command()
def run() -> None:
    """Publish one manager snapshot to the configured textfile."""
    try:
        settings = Settings()
        with APIClient(base_url=LOCAL_DOCKER_SOCKET, version="auto", timeout=settings.docker_timeout_seconds) as client:
            run_once(DockerEngine(client), TextfilePublisher(settings.output), time)
    except DockerSnapshotError as exc:
        console.print(str(exc), markup=False)
        raise typer.Exit(1) from exc
    except DockerException as exc:
        console.print(f"Docker API connection failed ({type(exc).__name__})", markup=False)
        raise typer.Exit(1) from exc
    except ValidationError as exc:
        console.print("Invalid SWARM_REPLICA_PROBE settings")
        raise typer.Exit(1) from exc
    except OSError as exc:
        console.print(f"Swarm replica textfile publication failed ({type(exc).__name__})", markup=False)
        raise typer.Exit(1) from exc
