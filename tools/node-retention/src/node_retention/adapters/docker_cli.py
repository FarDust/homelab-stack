"""Docker CLI operations and scoped Engine disk usage. Volumes are never pruned."""

from __future__ import annotations

import json
import os
import re
import subprocess
from collections.abc import Callable

from pydantic import BaseModel, ConfigDict, Field, StrictStr, ValidationError

from node_retention.adapters.docker_engine import DockerEngineBuildCache
from node_retention.adapters.docker_images import TaggedImages, stored_at
from node_retention.domain.errors import BuildCacheLookupError, ImageLookupError, MountScanError
from node_retention.domain.images import ImageRecord
from node_retention.domain.models import DanglingImage
from node_retention.domain.rules import IMAGE_ID

_UNITS = {"B": 1, "KB": 1000, "MB": 1000**2, "GB": 1000**3, "TB": 1000**4, "KIB": 1024, "MIB": 1024**2, "GIB": 1024**3}
_SIZE = re.compile(r"(?P<num>\d+(?:\.\d+)?)\s*(?P<unit>[KMGT]?i?B)", re.IGNORECASE)

_MOUNTS_FORMAT = '{{range .Mounts}}{{.Source}}{{"\\n"}}{{end}}'
_IMAGE_FORMAT = "{{.Image}}"
_MOUNT_SCAN_ROUNDS = 5
# Current CLIs print "error: no such object: <id>"; older ones "Error: No such object: <id>" or the daemon's
# "Error response from daemon: No such container: <id>".
_NO_SUCH_CONTAINER = re.compile(
    r"^(?:error|error response from daemon): no such (?:object|container): (?P<id>\S+)$", re.IGNORECASE
)

_FORBIDDEN_LONG_FLAGS = frozenset({"--all", "--volumes"})
_SHORT_FLAGS = re.compile(r"^-[A-Za-z]+(?:=.*)?$")
_IMAGE_DETAILS_FORMAT = (
    '{"Id":{{json .Id}},"RepoTags":{{json .RepoTags}},"RepoDigests":{{json .RepoDigests}},"Size":{{json .Size}}}'
)
_TEMPORARY_IMAGE_REF = re.compile(r"^node-retention-staged:[0-9a-f]{64}$")


class _ImageDetails(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    Id: str = Field(pattern=IMAGE_ID.pattern)
    RepoTags: list[StrictStr] | None
    RepoDigests: list[StrictStr] | None
    Size: int = Field(ge=0, strict=True)

    @property
    def referenced(self) -> bool:
        return bool(self.RepoTags or self.RepoDigests)


def forbidden_prune_flag(args: tuple[str, ...]) -> str | None:
    """The first argument that widens a prune beyond dangling images and aged build cache, or None.

    Applies to every argument list that contains `prune` (image, builder, system, container, volume, network):
    `--all` and `--volumes` with or without `=value`, and any short-flag cluster that contains `a` (`-a`, `-af`,
    `-fa`, `-a=true`). A flag value such as `until=24h` does not start with a dash and is not inspected.
    """
    if "prune" not in args:
        return None
    for arg in args:
        if arg.split("=", 1)[0] in _FORBIDDEN_LONG_FLAGS:
            return arg
        if _SHORT_FLAGS.match(arg) and "a" in arg.split("=", 1)[0][1:].lower():
            return arg
    return None


def _gone_ids(stderr: str, asked: list[str]) -> set[str] | None:
    """The asked ids that the daemon reported as missing, or None when stderr says anything else."""
    gone: set[str] = set()
    for line in stderr.splitlines():
        if not line.strip():
            continue
        match = _NO_SUCH_CONTAINER.match(line.strip())
        if match is None or match.group("id") not in asked:
            return None
        gone.add(match.group("id"))
    return gone


def parse_size(text: str) -> int:
    """Parse a Docker human size such as `6.298GB` or `0B`; raises ValueError when there is none."""
    match = _SIZE.search(text)
    if match is None:
        raise ValueError(f"no size in {text!r}")
    return int(float(match.group("num")) * _UNITS[match.group("unit").upper()])


class DockerCli:
    def __init__(
        self,
        helper_image: str,
        binary: str = "docker",
        timeout_s: float = 600.0,
        *,
        build_cache_reader: Callable[[str, float, str | None], int] | None = None,
    ) -> None:
        self._image = helper_image
        self._bin = binary
        self._timeout = timeout_s
        self._build_cache_reader = build_cache_reader or DockerEngineBuildCache().read
        self._tagged = TaggedImages(binary, timeout_s, self.data_root)

    def _run(self, *args: str) -> str:
        # Pruning is limited to dangling images and aged build cache; `-a/--all` would also remove every unused
        # tagged image, and `--volumes` named data. Refuse them whatever the caller passes.
        flag = forbidden_prune_flag(args)
        if flag is not None:
            raise ValueError(
                f"refusing a prune with {flag!r}: only dangling images and aged build cache may go: {args!r}"
            )
        done = subprocess.run([self._bin, *args], capture_output=True, text=True, timeout=self._timeout, check=True)
        return done.stdout

    def mount_sources(self) -> set[str]:
        """Host paths mounted into any container, read until a container listing shows nothing new.

        A container removed between the listing and `docker inspect` is gone, so it mounts nothing: only that answer
        ("no such object/container" for an id this scan asked about) is tolerated, and the remaining ids are inspected
        again. A container created meanwhile appears in the next listing. Any other inspect error (including a
        non-zero exit with empty stderr), a listing or inspect that fails, times out or cannot run, or a listing that
        keeps changing for `_MOUNT_SCAN_ROUNDS` rounds, raises `MountScanError`, because an unknown mount state never
        makes a path safe to delete (docs/adr/node_disk_retention_adr.md, "Container mount scan races").
        """
        return {line for line in self._container_facts(_MOUNTS_FORMAT) if line.startswith("/")}

    def container_image_ids(self) -> set[str]:
        """Image id of every container, running or stopped, with the same rules as the mount scan."""
        ids = self._container_facts(_IMAGE_FORMAT)
        if any(not IMAGE_ID.fullmatch(image_id) for image_id in ids):
            raise ImageLookupError("docker inspect returned a malformed container image id")
        return ids

    def _container_facts(self, fmt: str) -> set[str]:
        facts: set[str] = set()
        inspected: set[str] = set()
        for _ in range(_MOUNT_SCAN_ROUNDS):
            listed = self._list_containers()
            new = [cid for cid in listed if cid not in inspected]
            if not new:
                return facts
            facts |= self._inspect_containers(new, fmt)
            inspected.update(new)
        raise MountScanError(f"containers kept appearing for {_MOUNT_SCAN_ROUNDS} listings; mounts unknown")

    def _list_containers(self) -> list[str]:
        try:
            done = subprocess.run(
                [self._bin, "ps", "-aq"], capture_output=True, text=True, timeout=self._timeout, check=False
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            raise MountScanError(f"docker ps could not run: {type(exc).__name__}: {exc}") from exc
        if done.returncode != 0:
            raise MountScanError(f"docker ps failed ({done.returncode}): {done.stderr.strip()[-300:]}")
        return done.stdout.split()

    def _inspect_containers(self, ids: list[str], fmt: str) -> set[str]:
        remaining = list(ids)
        while remaining:
            try:
                done = subprocess.run(
                    # `--type container`: an id can never resolve to an image, network or volume of the same name.
                    [self._bin, "inspect", "--type", "container", "--format", fmt, *remaining],
                    capture_output=True,
                    text=True,
                    timeout=self._timeout,
                    check=False,
                )
            except (subprocess.TimeoutExpired, OSError) as exc:
                raise MountScanError(f"docker inspect could not run: {type(exc).__name__}: {exc}") from exc
            if done.returncode == 0:
                # Unstripped: a mounted directory may end in a space, and a shortened path would hide the mount.
                return {line for line in done.stdout.split("\n") if line}
            gone = _gone_ids(done.stderr, remaining)
            if gone is None or not gone:
                raise MountScanError(f"docker inspect failed ({done.returncode}): {done.stderr.strip()[-300:]}")
            # The answer for the survivors is not trusted from a failed call: inspect them again on their own.
            remaining = [cid for cid in remaining if cid not in gone]
        return set()

    def data_root(self) -> str:
        root = self._run("info", "--format", "{{.DockerRootDir}}").strip()
        if not root.startswith("/"):
            raise RuntimeError(f"docker info returned no DockerRootDir: {root!r}")
        return root

    def _dangling_ids(self) -> set[str]:
        try:
            ids = self._run("image", "ls", "--filter", "dangling=true", "--no-trunc", "--quiet").split()
        except (OSError, subprocess.SubprocessError) as exc:
            raise ImageLookupError(f"docker dangling image list failed ({type(exc).__name__})") from exc
        if any(not IMAGE_ID.fullmatch(image_id) for image_id in ids):
            raise ImageLookupError("docker dangling image list returned a malformed immutable ID")
        return set(ids)

    def _image_details(self, ids: list[str]) -> dict[str, _ImageDetails]:
        try:
            result = self._run("image", "inspect", "--format", _IMAGE_DETAILS_FORMAT, *ids)
            rows = [_ImageDetails.model_validate_json(line) for line in result.splitlines()]
        except (OSError, subprocess.SubprocessError, ValidationError) as exc:
            raise ImageLookupError(f"docker dangling image inspection failed ({type(exc).__name__})") from None
        by_id = {row.Id: row for row in rows}
        if set(by_id) != set(ids) or len(rows) != len(by_id):
            raise ImageLookupError("docker image inspection did not return the exact requested IDs")
        return by_id

    def dangling_images(self) -> list[DanglingImage]:
        ids = sorted(self._dangling_ids())
        if not ids:
            return []
        rows = [
            row
            for row in self._image_details(ids).values()
            if not row.referenced and not self._has_container_reference(row.Id)
        ]
        root = self.data_root() if rows else ""
        return [
            DanglingImage(image_id=row.Id, size_bytes=row.Size, placed_at=stored_at(root, row.Id)) for row in rows
        ]

    def _has_container_reference(self, image_id: str) -> bool:
        try:
            return bool(self._run("container", "ls", "--all", "--quiet", "--filter", f"ancestor={image_id}").strip())
        except (OSError, subprocess.SubprocessError) as exc:
            raise ImageLookupError(f"docker image container-reference check failed ({type(exc).__name__})") from exc

    def build_cache_reclaimable(self) -> int:
        try:
            # Docker's DOCKER_CONTEXT overrides DOCKER_HOST; preserve the same Engine as the other CLI operations.
            endpoint = os.environ.get("DOCKER_HOST") if not os.environ.get("DOCKER_CONTEXT") else None
            if not endpoint:
                endpoint = json.loads(self._run("context", "inspect", "--format", "{{json .Endpoints.docker.Host}}"))
            if not isinstance(endpoint, str) or not endpoint:
                raise BuildCacheLookupError("Docker context returned no Engine endpoint")
        except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
            raise BuildCacheLookupError(f"Docker context lookup failed ({type(exc).__name__})") from exc
        return self._build_cache_reader(endpoint, self._timeout, os.environ.get("DOCKER_API_VERSION") or None)

    def image_id(self, ref: str) -> str | None:
        try:
            done = subprocess.run(
                [self._bin, "image", "inspect", "--format", "{{.Id}}", ref],
                capture_output=True,
                text=True,
                timeout=self._timeout,
                check=False,
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            raise ImageLookupError(f"docker image inspect {ref!r} could not run: {type(exc).__name__}: {exc}") from exc
        if done.returncode == 0:
            observed = done.stdout.strip()
            if not IMAGE_ID.match(observed):
                raise ImageLookupError(f"docker image inspect {ref!r} returned {observed!r}, not a sha256 image id")
            return observed
        if "no such image" in done.stderr.lower():
            return None
        raise ImageLookupError(f"docker image inspect {ref!r} failed ({done.returncode}): {done.stderr.strip()[-200:]}")

    def remove_dangling_image(self, image_id: str, temporary_ref: str) -> bool:
        if not IMAGE_ID.fullmatch(image_id) or not _TEMPORARY_IMAGE_REF.fullmatch(temporary_ref):
            raise ImageLookupError("image removal requires the planned immutable ID and its unique temporary reference")
        if (
            image_id not in self._dangling_ids()
            or self._image_details([image_id])[image_id].referenced
            or self._has_container_reference(image_id)
        ):
            return False
        if self.image_id(temporary_ref) is not None:
            raise ImageLookupError("planned temporary reference already exists; preserve it for the owning manifest")
        # Remove by our private reference, not by ID: Docker never deletes a concurrent owner's tag this way.
        # No force or implicit parent removal. The manifest records the reference before tagging, so even a killed
        # process leaves recoverable safe custody. An imported image must have its owner tag in the load archive.
        self._run("image", "tag", image_id, temporary_ref)
        if self.image_id(temporary_ref) != image_id:
            raise ImageLookupError("temporary removal reference does not match the planned image ID")
        self._run("image", "rm", "--no-prune", temporary_ref)
        if self.image_id(temporary_ref) is not None:
            raise ImageLookupError("docker image removal returned success but the temporary reference is still present")
        # The image can legitimately survive because a different owner tagged it while the deletion was underway.
        return self.image_id(image_id) is None

    def tagged_images(self) -> list[ImageRecord]:
        return self._tagged.tagged()

    def registry_has(self, digest_ref: str) -> bool:
        return self._tagged.registry_has(digest_ref)

    def remove_unused_image(self, image_id: str, refs: list[str]) -> bool:
        return self._tagged.remove(image_id, refs, self._has_container_reference)

    def remove_path_as_root(self, path: str) -> None:
        """Remove one path (tree) with a helper container that mounts only its parent directory."""
        parent, _, name = path.rstrip("/").rpartition("/")
        if not parent or not name or name in {".", ".."}:
            raise ValueError(f"refusing to remove {path!r} as root")
        self._run("run", "--rm", "--network", "none", "-v", f"{parent}:/p", self._image, "rm", "-rf", f"/p/{name}")

    def prune_build_cache(self, older_than_hours: int) -> int:
        return self._reclaimed(self._run("builder", "prune", "--force", "--filter", f"until={older_than_hours}h"))

    @staticmethod
    def _reclaimed(output: str) -> int:
        match = re.search(r"Total(?: reclaimed space)?:\s*(.+)", output)
        if match is None:
            raise RuntimeError(f"docker prune printed no reclaimed total: {output[-200:]!r}")
        return parse_size(match.group(1))
