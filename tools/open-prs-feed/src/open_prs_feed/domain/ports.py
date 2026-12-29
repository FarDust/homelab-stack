"""Ports the use case depends on; adapters live in `open_prs_feed.adapters`."""

from __future__ import annotations

from datetime import datetime
from typing import Protocol

from open_prs_feed.domain.models import OpenPr, OwnerPrs


class PullRequestSource(Protocol):
    def open_prs(self, repo: str) -> list[OpenPr]:
        """Every open PR of `repo`, or a FeedError. Never a partial list."""
        ...

    def open_prs_of_owner(self, owner: str) -> OwnerPrs:
        """Every repository `owner` owns with every open PR, or a FeedError. Never a partial answer."""
        ...


class ServiceImageSource(Protocol):
    def service_images(self) -> tuple[int, set[str]]:
        """Number of services and the images of every current and previous spec, or a FeedError. Never partial."""
        ...


class RegistryDigests(Protocol):
    def digests(self, repository: str) -> set[str]:
        """Every `image@sha256:...` the registry repository serves now, or a FeedError. Never partial."""
        ...


class AtomicSink(Protocol):
    def describe(self, name: str) -> str: ...

    def write(self, name: str, data: bytes) -> None:
        """Replace file `name` with `data` in one rename, after checking the written size; or raise SinkError."""
        ...


class Clock(Protocol):
    def now(self) -> datetime: ...
