"""Typed runtime settings (`OPEN_PRS_FEED_*`, optionally from an env file)."""

from __future__ import annotations

from pathlib import Path, PurePosixPath
from typing import Annotated

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from open_prs_feed.domain.models import OWNER_RE, REPO_RE


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="OPEN_PRS_FEED_", extra="ignore")

    # At least one of these: owners whose every repository is covered (one GraphQL query each), and single
    # owner/name repositories outside those owners. Cover every repository that has PR-tied job dirs on the node.
    # Comma-separated in the environment (`OWNERS=a,b`), so env files need no quote characters.
    owners: Annotated[list[str], NoDecode] = Field(default_factory=list)
    repos: Annotated[list[str], NoDecode] = Field(default_factory=list)
    # Directory that receives the files: local path, or an absolute POSIX path on `ssh_host`.
    output_dir: str = Field(min_length=1)
    # When set, files are written on this host through OpenSSH (`ssh_command`) instead of locally.
    ssh_host: str | None = None
    # The key on `ssh_host` is restricted to `deploy/open-prs-feed-receive.sh` (dedicated least-privilege key).
    ssh_forced_command: bool = False
    numbers_file: str = "open-prs.json"
    detail_file: str = "open-prs.detail.json"
    gh_command: list[str] = Field(default_factory=lambda: ["gh"], min_length=1)
    ssh_command: list[str] = Field(default_factory=lambda: ["ssh"], min_length=1)
    # `publish-service-images`: SSH alias of a Swarm manager, and the Artifact Registry repositories whose digests the
    # consumer node has no login for.
    swarm_manager: str | None = Field(default=None, pattern=r"^[A-Za-z0-9][\w.@-]*$")
    registry_repositories: Annotated[list[str], NoDecode] = Field(default_factory=list)
    service_images_file: str = "service-images.json"
    gcloud_command: list[str] = Field(default_factory=lambda: ["gcloud"], min_length=1)
    registry_timeout_s: float = Field(default=120.0, gt=0)
    limit: int = Field(default=500, ge=2)
    gh_timeout_s: float = Field(default=60.0, gt=0)
    ssh_timeout_s: float = Field(default=60.0, gt=0)
    allow_empty: bool = False
    # Fewest repositories an owner query must return; catches a gh login that silently lost private-repo scope.
    min_owner_repos: int = Field(default=1, ge=1)

    @field_validator("owners", "repos", "registry_repositories", mode="before")
    @classmethod
    def _split(cls, v: object) -> object:
        if isinstance(v, str):
            return [part.strip() for part in v.split(",") if part.strip()]
        return v

    @field_validator("repos")
    @classmethod
    def _repos(cls, v: list[str]) -> list[str]:
        bad = [r for r in v if not REPO_RE.match(r)]
        if bad:
            raise ValueError(f"repositories must be owner/name: {bad}")
        if len(set(v)) != len(v):
            raise ValueError("repositories repeat")
        return v

    @field_validator("owners")
    @classmethod
    def _owners(cls, v: list[str]) -> list[str]:
        bad = [o for o in v if not OWNER_RE.match(o)]
        if bad:
            raise ValueError(f"owners must be GitHub logins: {bad}")
        if len(set(v)) != len(v):
            raise ValueError("owners repeat")
        return v

    @field_validator("numbers_file", "detail_file", "service_images_file")
    @classmethod
    def _plain_name(cls, v: str) -> str:
        if not v or "/" in v or "\\" in v or v.startswith("."):
            raise ValueError(f"file name must be a plain name without directories: {v!r}")
        return v

    @model_validator(mode="after")
    def _paths(self) -> Settings:
        if not self.owners and not self.repos:
            raise ValueError("set OPEN_PRS_FEED_OWNERS or OPEN_PRS_FEED_REPOS (or both)")
        if len({self.numbers_file, self.detail_file, self.service_images_file}) != 3:
            raise ValueError("numbers_file, detail_file and service_images_file must differ")
        if self.ssh_host is not None and (not self.ssh_host or self.ssh_host.startswith("-")):
            raise ValueError("ssh_host must be a host or ~/.ssh/config alias, not empty or an option")
        if self.ssh_forced_command and self.ssh_host is None:
            raise ValueError("ssh_forced_command needs ssh_host")
        if self.ssh_host is not None and not PurePosixPath(self.output_dir).is_absolute():
            raise ValueError("output_dir must be an absolute POSIX path when ssh_host is set")
        return self

    def local_dir(self) -> Path:
        return Path(self.output_dir)

    def remote_dir(self) -> PurePosixPath:
        return PurePosixPath(self.output_dir)
