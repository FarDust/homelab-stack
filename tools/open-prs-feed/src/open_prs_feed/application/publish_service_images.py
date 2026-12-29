"""Publish the images of every service, as decided in docs/adr/open_prs_feed_adr.md ("Service images (0.3.0)")."""

from __future__ import annotations

from collections.abc import Sequence

from open_prs_feed.domain.ports import AtomicSink, Clock, RegistryDigests, ServiceImageSource
from open_prs_feed.domain.service_images import ServiceImagesSnapshot


class PublishServiceImages:
    """Every source must answer before the file is replaced; the first failure keeps the previous one."""

    def __init__(
        self,
        services: ServiceImageSource,
        registry: RegistryDigests,
        repositories: Sequence[str],
        clock: Clock,
        sink: AtomicSink,
        name: str,
    ) -> None:
        self._services = services
        self._registry = registry
        self._repositories = tuple(repositories)
        self._clock = clock
        self._sink = sink
        self._name = name

    def __call__(self) -> ServiceImagesSnapshot:
        # Taken before the reads: the facts are at least this old.
        started = self._clock.now()
        count, refs = self._services.service_images()
        digests: set[str] = set()
        for repository in self._repositories:
            digests |= self._registry.digests(repository)
        snapshot = ServiceImagesSnapshot(
            generated_at=started,
            services=count,
            service_refs=tuple(sorted(refs)),
            registry_digests=tuple(sorted(digests)),
        )
        self._sink.write(self._name, snapshot.render())
        return snapshot
