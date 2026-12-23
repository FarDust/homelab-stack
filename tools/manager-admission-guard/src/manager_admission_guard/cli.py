"""Composition root: settings, adapters and the guard loop."""

import json
import os
import re
from pathlib import Path
from time import time

import typer
import uvicorn
from docker import APIClient
from docker.errors import DockerException
from pydantic import Field, PositiveInt, ValidationError, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from rich.console import Console

from manager_admission_guard.adapters.authz_api import create_app
from manager_admission_guard.adapters.docker_engine import DockerEngine
from manager_admission_guard.adapters.ledger import JsonlLedger, LedgerError
from manager_admission_guard.adapters.procfs import ProcfsError, ProcfsSignals
from manager_admission_guard.application.guard import AdmissionGuard, EngineError
from manager_admission_guard.domain.build_policy import BuildPolicy
from manager_admission_guard.domain.policy import Caps, Policy

app = typer.Typer(no_args_is_help=True)
console = Console(stderr=True)
LOCAL_DOCKER_SOCKET = "unix:///var/run/docker.sock"


class Settings(BaseSettings):
    """Thresholds are explained in docs/adr/manager_admission_guard_adr.md."""

    model_config = SettingsConfigDict(env_prefix="MANAGER_ADMISSION_GUARD_")
    max_adhoc: PositiveInt = 2
    cpu_refuse_pct: float = 85.0
    memory_refuse_pct: float = 10.0
    min_swap_free_mib: PositiveInt = 256
    # buildx builders are refused too: builds run on frost-fang (docs/adr/manager_build_refusal_adr.md).
    test_job_patterns: list[str] = [
        r"^pgtest-",
        r"^di-ci-",
        r"-bench-",
        r"-pr\d+-pg$",
        r"^di-web",
        r"^buildx_buildkit_",
    ]
    exempt_name_patterns: list[str] = []
    cap_cpu_shares: PositiveInt = 128
    cap_cpus_milli: int = Field(default=1000, ge=10)  # quota >= 1 ms per 100 ms period
    cap_memory_mib: PositiveInt = 1024
    ledger: Path = Path("/var/lib/manager-admission-guard/decisions.jsonl")
    docker_timeout_seconds: PositiveInt = 30

    @field_validator("test_job_patterns", "exempt_name_patterns")
    @classmethod
    def require_valid_regex(cls, value: list[str]) -> list[str]:
        for item in value:
            try:
                re.compile(item)
            except re.error as exc:
                raise ValueError(f"invalid regular expression {item!r}: {exc}") from exc
        return value

    def policy(self) -> Policy:
        return Policy(
            max_adhoc=self.max_adhoc,
            cpu_refuse_pct=self.cpu_refuse_pct,
            memory_refuse_pct=self.memory_refuse_pct,
            min_swap_free_bytes=self.min_swap_free_mib << 20,
            test_job_patterns=tuple(re.compile(item) for item in self.test_job_patterns),
            exempt_name_patterns=tuple(re.compile(item) for item in self.exempt_name_patterns),
            caps=Caps(
                cpu_shares=self.cap_cpu_shares,
                nano_cpus=self.cap_cpus_milli * 1_000_000,
                memory_bytes=self.cap_memory_mib << 20,
            ),
        )


def _settings() -> Settings:
    try:
        return Settings()
    except ValidationError as exc:
        console.print("Invalid MANAGER_ADMISSION_GUARD settings", markup=False)
        raise typer.Exit(2) from exc


@app.callback()
def main() -> None:
    """Admit, cap or refuse ad-hoc containers started on the Swarm manager."""


@app.command()
def signals() -> None:
    """Print the host signals the guard decides on, as JSON."""
    try:
        reading = ProcfsSignals().read()
    except ProcfsError as exc:
        console.print(str(exc), markup=False)
        raise typer.Exit(1) from exc
    print(json.dumps(reading.__dict__))


class AuthzSettings(BaseSettings):
    """Build refusal plugin; see docs/adr/manager_build_refusal_adr.md."""

    model_config = SettingsConfigDict(env_prefix="MANAGER_BUILD_REFUSAL_")
    manager: str = Field(default="fardustdev", min_length=1)
    build_node: str = Field(default="frost-fang", min_length=1)


SYSTEMD_FIRST_FD = 3


@app.command()
def authz() -> None:
    """Serve the Docker authorization plugin that refuses image builds, on the systemd-activated socket."""
    try:
        settings = AuthzSettings()
    except ValidationError as exc:
        console.print("Invalid MANAGER_BUILD_REFUSAL settings", markup=False)
        raise typer.Exit(2) from exc
    if os.environ.get("LISTEN_FDS") != "1" or os.environ.get("LISTEN_PID") != str(os.getpid()):
        console.print("expected exactly one socket from systemd (manager-build-refusal.socket)", markup=False)
        raise typer.Exit(2)
    # The socket is ours now; children must not inherit the activation variables (as sd_listen_fds(1)).
    del os.environ["LISTEN_FDS"], os.environ["LISTEN_PID"]
    os.environ.pop("LISTEN_FDNAMES", None)

    def record(row: dict[str, object]) -> None:
        print(json.dumps({"ts": time(), **row}), flush=True)

    policy = BuildPolicy(manager=settings.manager, build_node=settings.build_node)
    config = uvicorn.Config(create_app(policy, record), fd=SYSTEMD_FIRST_FD, access_log=False, lifespan="off")
    server = uvicorn.Server(config)
    server.run()
    if not server.started:
        console.print("plugin server failed to start", markup=False)
        raise typer.Exit(1)
    # A normal stop (SIGTERM from systemctl stop) exits 0.


@app.command()
def run() -> None:
    """Follow container start events and apply the policy until the stream fails."""
    settings = _settings()
    policy = settings.policy()

    def report(exc: Exception) -> None:
        console.print(f"action failed: {exc}", markup=False)

    try:
        with APIClient(base_url=LOCAL_DOCKER_SOCKET, version="auto", timeout=settings.docker_timeout_seconds) as api:
            guard = AdmissionGuard(policy, ProcfsSignals(), DockerEngine(api), JsonlLedger(settings.ledger), time)
            guard.run(report)
    except LedgerError as exc:  # a decision that cannot be recorded stops the guard
        console.print(f"ledger write failed ({exc})", markup=False)
        raise typer.Exit(1) from exc
    except (EngineError, ProcfsError) as exc:
        console.print(str(exc), markup=False)
        raise typer.Exit(1) from exc
    except DockerException as exc:
        console.print(f"Docker API connection failed ({type(exc).__name__})", markup=False)
        raise typer.Exit(1) from exc
    console.print("Docker event stream ended", markup=False)
    raise typer.Exit(1)
