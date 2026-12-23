"""Open pull requests from the files a GitHub-capable job writes; as decided in docs/adr/node_disk_retention_adr.md."""

from __future__ import annotations

import json
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, PositiveInt, ValidationError

from node_retention.domain.ports import Clock
from node_retention.domain.rules import OpenPrs

_REPO = r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$"


class _Pr(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)

    repo: str = Field(pattern=_REPO)
    number: PositiveInt


class _Detail(BaseModel):
    """The part of `open-prs.detail.json` this policy reads. Without `covered_repos` no PR can be called closed."""

    model_config = ConfigDict(extra="ignore", strict=True)

    covered_repos: list[str] = Field(min_length=1)
    prs: list[_Pr]


class OpenPrsFile:
    """`open_prs()` reads `[201, 382]`. Missing, stale or malformed files answer None (unknown), never an empty set.

    The detail file adds the repository of each PR and the list of covered repositories. It only narrows a protection
    that the numbers file gives, so when it is missing, stale or malformed every number protects in any repository.
    """

    def __init__(self, path: Path | None, max_age_s: float, clock: Clock, detail_path: Path | None = None) -> None:
        self._path = path
        self._detail_path = detail_path
        self._max_age_s = max_age_s
        self._clock = clock

    def _fresh_text(self, path: Path | None) -> str | None:
        if path is None:
            return None
        try:
            age = self._clock.now() - path.stat().st_mtime
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return None
        return None if age > self._max_age_s or age < -60 else text

    def open_prs(self) -> OpenPrs | None:
        text = self._fresh_text(self._path)
        if text is None:
            return None
        try:
            data = json.loads(text)
        except ValueError:
            return None
        if not isinstance(data, list):
            return None
        if not all(isinstance(n, int) and not isinstance(n, bool) and n > 0 for n in data):
            return None
        detail = self._detail()
        if detail is None:
            return OpenPrs(numbers=frozenset(data))
        by_repo = frozenset((pr.repo.lower(), pr.number) for pr in detail.prs)
        return OpenPrs(
            # The detail file is written first, so it can be one generation newer: a PR in either file is open.
            numbers=frozenset(data) | {number for _, number in by_repo},
            by_repo=by_repo,
            repos=frozenset(repo.lower() for repo in detail.covered_repos),
        )

    def _detail(self) -> _Detail | None:
        text = self._fresh_text(self._detail_path)
        if text is None:
            return None
        try:
            return _Detail.model_validate_json(text)
        except ValidationError:
            return None
