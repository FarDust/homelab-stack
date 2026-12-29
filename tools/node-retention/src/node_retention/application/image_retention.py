"""Tagged images that nothing uses any more.

Decision record: docs/adr/node_disk_retention_adr.md, "Unused tagged images (0.21.0)". Read-only: it proposes exact
image ids with the exact tags to remove. An image goes only when every check below passes; anything unknown keeps it and
is listed in `skipped` with the reason:

1. no tag matches `image_keep_globs` (the `retained-*` tags of the maintenance job, rollback and weight images);
2. no container, running or stopped, uses it;
3. it came from a registry (it has a digest), so it was not only built here;
4. the node was watched for the whole gate, and the image arrived, and was last seen under a container, longer ago than the age gate. The gate is
   `image_unused_days`, or `image_unused_pressure_days` while Docker's filesystem is above `docker_pressure_percent`;
5. the feed of Swarm service specs is fresh and no current or previous spec names it;
6. no waiting or running job of the ledger names it;
7. the registry of every tag still serves the digest, so a later run can pull it again.
"""

from __future__ import annotations

from node_retention.application import image_use
from node_retention.application.planning_types import Ports
from node_retention.config import Settings
from node_retention.domain.images import ImageRecord, ServiceImages, named_in, normalized
from node_retention.domain.models import Candidate, Category, Skipped
from node_retention.domain.rules import name_matches_any, unfinished_job_texts

DAY = 86400.0


def under_pressure(settings: Settings, ports: Ports) -> bool:
    return ports.fs.used_percent(ports.docker.data_root()) >= settings.docker_pressure_percent


class UnusedImagePolicy:
    def __init__(self, settings: Settings, ports: Ports, skipped: list[Skipped], now: float, *, pressure: bool) -> None:
        self._s = settings
        self._p = ports
        self._skipped = skipped
        self._now = now
        self._days = settings.image_unused_pressure_days if pressure else settings.image_unused_days

    def candidates(self) -> list[Candidate]:
        s, p = self._s, self._p
        if not s.image_unused_enabled:
            return []
        used = p.docker.container_image_ids()
        use = image_use.load(s)
        seen = use.seen if use else {}
        # The guard may have written the record after this plan started; read the clock again, not `self._now`.
        self._watched = use.watched_for(p.clock.now()) if use else 0.0
        services = p.services.service_images()
        jobs = unfinished_job_texts(p.jobs.rows(), p.procs.is_alive)
        chosen: list[Candidate] = []
        for image in p.docker.tagged_images():
            if image.image_id in used:
                continue
            reason = self._kept(image, seen.get(image.image_id), services, jobs)
            if reason is not None:
                self._skipped.append(
                    Skipped(path=f"docker:image:{image.tags[0]}", size_bytes=image.size_bytes, reason=reason)
                )
                continue
            chosen.append(
                Candidate(
                    category=Category.DOCKER_UNUSED_IMAGES,
                    action="docker_image_remove",
                    path=f"docker:image:{image.image_id}",
                    image_id=image.image_id,
                    image_refs=list(image.tags),
                    image_digests=list(image.digests),
                    size_bytes=image.size_bytes,
                    age_seconds=self._age(image, seen.get(image.image_id)),
                    reason=(
                        f"no container, service or job uses it for {self._days:g} days and its registry has it "
                        "(size is an upper bound; layers may be shared)"
                    ),
                )
            )
        # Oldest first: a run that stops on I/O pressure has removed the least likely to return.
        return sorted(chosen, key=lambda c: -c.age_seconds)

    def _can_come_back(self, image: ImageRecord, services: ServiceImages) -> bool:
        """Every tag's own repository serves the digest: a local alias of a pulled image could not be pulled again."""
        for repository in {tag.rsplit(":", 1)[0] for tag in image.tags}:
            digests = [d for d in image.digests if normalized(d.split("@", 1)[0]) == normalized(repository)]
            if not any(services.confirms(d) or self._p.docker.registry_has(d) for d in digests):
                return False
        return True

    def _age(self, image: ImageRecord, last_seen: float | None) -> float:
        return self._now - max(self._now if image.placed_at is None else image.placed_at, last_seen or 0.0)

    def _kept(
        self, image: ImageRecord, last_seen: float | None, services: ServiceImages | None, jobs: list[str]
    ) -> str | None:
        """Why the image stays, or None. The registry is asked last, and only about images that pass the rest."""
        held = next((g for g in self._s.image_keep_globs if any(name_matches_any(t, [g]) for t in image.tags)), None)
        if held is not None:
            return f"image kept by the name rule {held}"
        if not image.digests:
            return "image has no registry digest; it may exist only here"
        if image.placed_at is None:
            return "image arrival time cannot be read"
        age = self._age(image, last_seen)
        if age < self._days * DAY:
            return f"image arrived or was used {age / 3600:.1f} h ago, gate {self._days * 24:.0f} h"
        if self._watched < self._days * DAY:
            return f"image use on this node is not known for the whole gate of {self._days * 24:.0f} h yet"
        if services is None:
            return "image kept: the Swarm service image feed is missing or stale"
        if services.uses(image):
            return "image of a current or previous service release"
        if (named := named_in(image, jobs)) is not None:
            return f"image named by an unfinished job ({named})"
        if not self._can_come_back(image, services):
            return "image digest not confirmed by its registry for every tag"
        return None
