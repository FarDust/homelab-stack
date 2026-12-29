"""Rules about image references. Pure helpers of `application/image_retention.py`; no I/O.

Decision record: docs/adr/node_disk_retention_adr.md, "Unused tagged images (0.21.0)".
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from pydantic import BaseModel, ConfigDict, Field

_DIGEST = re.compile(r"sha256:[0-9a-f]{64}$")


class ImageRecord(BaseModel):
    """One local image with every name that points to it."""

    model_config = ConfigDict(frozen=True)

    image_id: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    tags: tuple[str, ...]
    digests: tuple[str, ...]  # `repository@sha256:...`, only for images that came from or went to a registry
    size_bytes: int = Field(ge=0)
    # When the image was last pulled, loaded, built or tagged on this node; None when that cannot be read.
    placed_at: float | None


def normalized(ref: str) -> str:
    """`docker.io/library/rust:1` and `rust:1` are one image."""
    for prefix in ("docker.io/", "index.docker.io/"):
        ref = ref.removeprefix(prefix)
    return ref.removeprefix("library/")


def with_tag(ref: str) -> str:
    """Docker reads a reference with neither tag nor digest as `latest`."""
    return ref if "@" in ref or ":" in ref.rsplit("/", 1)[-1] else f"{ref}:latest"


def digest_of(ref: str) -> str | None:
    match = _DIGEST.search(ref)
    return match.group(0) if match else None


class ServiceImages(BaseModel):
    """Images of every Swarm service: the current spec and the previous one (the rollback target)."""

    model_config = ConfigDict(frozen=True)

    refs: frozenset[str]
    # `repository@sha256:...` that the feed's host read from the registries this node has no login for.
    registry_digests: frozenset[str] = frozenset()

    def confirms(self, digest_ref: str) -> bool:
        return digest_ref in self.registry_digests

    def uses(self, image: ImageRecord) -> bool:
        """True when a service names the image by digest or by tag (a tag counts even when a digest pins it)."""
        digests = {digest_of(ref) for ref in self.refs} - {None}
        tags = {normalized(with_tag(ref).split("@", 1)[0]) for ref in self.refs}
        return any(digest_of(d) in digests for d in image.digests) or any(normalized(t) in tags for t in image.tags)


def named_in(image: ImageRecord, texts: Iterable[str]) -> str | None:
    """The first name of the image that a text holds: a tag with or without its registry path, a digest, the image id
    (full or the 12 characters Docker prints), or the bare repository of a `latest` tag."""
    names = {name for tag in image.tags for name in (tag, normalized(tag), tag.rsplit("/", 1)[-1])}
    names |= {n.removesuffix(":latest") for n in names if n.endswith(":latest")}
    names |= {digest.split("@", 1)[1] for digest in image.digests}
    names.add(image.image_id.removeprefix("sha256:")[:12])
    return next((name for name in sorted(names) for text in texts if name in text), None)
