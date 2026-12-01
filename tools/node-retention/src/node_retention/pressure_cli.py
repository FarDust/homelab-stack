"""Capture and evaluate a correlated pressure observation for admission."""
import json
from dataclasses import asdict
from time import monotonic
from typing import Annotated

import typer
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from pydantic_settings import BaseSettings, SettingsConfigDict
from rich.console import Console

from node_retention.adapters.pressure_window import sample_pressure
from node_retention.domain.pressure_window import AdmissionLimits, PressureUnknown, pressure_refusal


class PressureSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="FROST_PRESSURE_", extra="forbid")
    devices: list[str] = Field(min_length=1)


class Policy(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    memory_psi: float
    cpu_psi: float
    io_full_psi: float
    swapout_pages: int
    swapin_pages: int
    swap_free_cold_kb: int
    min_headroom_kb: int
    cold_headroom_kb: int
    job_kb: int
    shm_reserve_kb: int
    shm_budget_kb: int
    shm_min_free_kb: int
    await_limits_ms: dict[str, float]


app = typer.Typer(add_completion=False)


@app.command()
def sample(device: Annotated[list[str], typer.Option(help="Kernel diskstats name, including swap and relevant I/O devices.")],
           policy_json: Annotated[str, typer.Option(help="Complete reviewed admission limits as JSON.")] = "") -> None:
    try:
        settings = PressureSettings(devices=device)
        if len(set(settings.devices)) != len(settings.devices):
            raise PressureUnknown("duplicate configured device")
        limits = AdmissionLimits(**Policy.model_validate_json(policy_json).model_dump()) if policy_json else None
        observation = sample_pressure(set(settings.devices))
        result = asdict(observation)
        if limits is None:
            result["assessment"] = "observation-only"
        else:
            reason = pressure_refusal(memory_psi=observation.memory_some, cpu_psi=observation.cpu_some,
                io_full_psi=observation.io_full, headroom_kb=observation.headroom_kb,
                swap_free_kb=observation.swap_free_kb, shm_used_kb=observation.shm_used_kb,
                shm_free_kb=observation.shm_free_kb, window=observation.window, limits=limits)
            if not 0 <= monotonic() - observation.observed_monotonic <= 1:
                raise PressureUnknown("observation stale before assessment")
            result["assessment"] = "refused" if reason else "pressure-pass-only"
            result["reason"] = reason
    except (PressureUnknown, ValidationError) as exc:
        Console(stderr=True).print(f"[red]Pressure unknown:[/red] {exc}")
        raise typer.Exit(code=2) from exc
    typer.echo(json.dumps(result, sort_keys=True, allow_nan=False))
    if result["assessment"] == "refused":
        raise typer.Exit(code=75)


if __name__ == "__main__":
    app()
