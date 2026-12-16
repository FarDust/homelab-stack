"""Typed runtime settings (`MEMORY_GUARD_*`, optionally from an env file)."""

from __future__ import annotations

import socket
from pathlib import Path
from typing import Annotated

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from memory_guard.domain.volumes import UNASSIGNED_ROLE, parse_roles


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="MEMORY_GUARD_", extra="ignore")

    state_dir: Path
    # Argument list separated by `|` (env files need no quote characters); `{message}` is replaced by the alert text.
    # Required: no silent default alert path.
    alert_command: Annotated[list[str], NoDecode] = Field(min_length=1)
    # Text that must appear in the alert command's stdout to count as delivered (agent-bridge prints "delivered <id>").
    alert_confirm: str = "delivered"
    alert_timeout_s: float = Field(default=60.0, gt=0)
    host: str = Field(default_factory=socket.gethostname, min_length=1)
    min_free_virtual_gb: float = Field(default=8.0, gt=0)
    min_free_ram_gb: float = Field(default=1.0, gt=0)
    # Kernel non-paged pool as a share of physical RAM (about 6.2 GiB on 31 GB). Reminder and growth step:
    # docs/adr/memory_guard_adr.md, addendum 2026-11-27 (0.5.0).
    max_nonpaged_pct: float = Field(default=20.0, gt=0, le=100)
    nonpaged_reminder_h: float = Field(default=6.0, gt=0)
    nonpaged_growth_gb: float = Field(default=1.0, gt=0)
    samples: int = Field(default=2, ge=1)
    alert_interval_min: float = Field(default=30.0, gt=0)
    top_n: int = Field(default=10, ge=1)
    # Opt-in WSL page-cache drop (docs/adr/memory_guard_adr.md, addendum 0.2.0). Kill switch: set to false.
    reclaim_enabled: bool = True
    reclaim_samples: int = Field(default=2, ge=1)
    reclaim_min_interval_min: float = Field(default=10.0, gt=0)
    reclaim_max_per_hour: int = Field(default=6, ge=1)
    reclaim_timeout_s: float = Field(default=60.0, gt=0)
    reclaim_settle_s: float = Field(default=20.0, ge=0)
    # Cause attribution (docs/adr/memory_guard_adr.md, addendum 0.3.0). Base URL of the Ollama API, for `GET /api/ps`.
    # Unset: the alert says "cause unknown: MEMORY_GUARD_OLLAMA_URL is not set" instead of guessing.
    ollama_url: str | None = None
    ollama_timeout_s: float = Field(default=5.0, gt=0)
    # Host GPU dedicated memory at or above this, with no Ollama model resident, is reported as another GPU consumer.
    gpu_other_gb: float = Field(default=4.0, gt=0)
    # Codex desktop app-server fan-out (docs/adr/memory_guard_adr.md, addendum 2026-12-16, 0.7.0): alert when the
    # descendants of `codex.exe` exceed the count or their node private bytes exceed the size. Kill switch: false.
    codex_fanout_enabled: bool = True
    codex_process_name: str = Field(default="codex.exe", min_length=1)
    codex_max_descendants: int = Field(default=150, ge=1)
    codex_max_node_gb: float = Field(default=8.0, gt=0)
    wsl_distro: str = Field(default="Ubuntu", min_length=1)
    # Commit-headroom textfile for node-exporter in the guest (docs/adr/memory_guard_adr.md, addendum 0.4.0).
    # Feature flag, off by default: `publish-headroom` exits 0 without touching WSL while false.
    headroom_publish_enabled: bool = False
    headroom_host_label: str = Field(default="gabriel-pc", pattern=r"^[A-Za-z0-9_.:-]+$")
    headroom_timeout_s: float = Field(default=30.0, gt=0)
    # Fixed-volume free space textfile (docs/adr/memory_guard_adr.md, addendum 2026-12-02, 0.6.0), written by the same
    # `publish-headroom` run. Feature flag, off by default. Roles: `E:=work|D:=full-ok`. The alert rule skips role
    # `full-ok`; a configured volume that is not found is published as `memory_guard_volume_configured_missing`.
    volumes_publish_enabled: bool = False
    volume_roles: Annotated[dict[str, str], NoDecode] = Field(default_factory=dict)
    # Unlisted volumes are published with this role; the default `unassigned` makes a missing mapping visible
    # in the labels while the alert still covers it.
    volume_default_role: str = Field(default=UNASSIGNED_ROLE, pattern=r"^[a-z][a-z0-9-]*$")

    @field_validator("volume_roles", mode="before")
    @classmethod
    def _parse_roles(cls, value: object) -> object:
        return parse_roles(value) if isinstance(value, str) else value

    @field_validator("alert_command", mode="before")
    @classmethod
    def _split_command(cls, value: object) -> object:
        return [part for part in value.split("|") if part] if isinstance(value, str) else value
