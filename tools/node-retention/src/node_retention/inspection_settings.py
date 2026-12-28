"""Typed settings for read-only handle inspection, separate from destructive retention configuration."""

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class InspectionSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="NODE_RETENTION_INSPECTION_", extra="ignore")

    expected_pid_namespace: str | None = Field(default=None, pattern=r"^pid:\[\d+\]$")
    budget_seconds: float = Field(default=30, gt=0, le=300, allow_inf_nan=False)
    max_entries: int = Field(default=100_000, gt=0, le=1_000_000)
    max_threads: int = Field(default=100_000, gt=0, le=1_000_000)
