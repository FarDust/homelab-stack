"""Runtime settings (`DRIVE_HEALTH_*`)."""

from __future__ import annotations

import socket

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

TEXTFILE = "/var/lib/node_exporter/textfile_collector/drive_health.prom"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="DRIVE_HEALTH_", env_file_encoding="utf-8", extra="forbid")

    host: str = Field(default_factory=lambda: socket.gethostname().lower())
    smartctl: str = "smartctl"
    textfile: str = TEXTFILE
    wsl_distro: str | None = None  # set on a Windows host: publish into this running WSL guest
    exclude: list[str] = Field(default_factory=list)  # short device names, e.g. ["sdc"]
    timeout_s: float = 60.0
