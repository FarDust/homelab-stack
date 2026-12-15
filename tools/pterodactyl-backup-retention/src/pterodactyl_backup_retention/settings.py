"""Typed runtime configuration (environment prefix PTERO_RETENTION_)."""

from __future__ import annotations

from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="PTERO_RETENTION_")

    panel_url: str
    server_id: str = "a807fa13"
    server_uuid: str = "a807fa13-7cf3-4127-8ee1-7b4ae59179eb"
    bucket: str
    archive_prefix: str = "pterodactyl-archive"
    trust_agent_url: str
    token_url: str
    client_id: str = "pterodactyl-backup-retention"
    client_secret_file: Path
    metrics_path: Path
    gcloud: str = "gcloud"
