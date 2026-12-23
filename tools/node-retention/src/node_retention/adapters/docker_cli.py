"""Docker adapter through the `docker` CLI. Only images and build cache are pruned; volumes are never touched."""

from __future__ import annotations

import json
import re
import subprocess

from node_retention.domain.errors import ImageLookupError, MountScanError
from node_retention.domain.rules import IMAGE_ID

_UNITS = {"B": 1, "KB": 1000, "MB": 1000**2, "GB": 1000**3, "TB": 1000**4, "KIB": 1024, "MIB": 1024**2, "GIB": 1024**3}
_SIZE = re.compile(r"(?P<num>\d+(?:\.\d+)?)\s*(?P<unit>[KMGT]?i?B)", re.IGNORECASE)

_MOUNTS_FORMAT = '{{range .Mounts}}{{.Source}}{{"\\n"}}{{end}}'
_MOUNT_SCAN_ROUNDS = 5
# Current CLIs print "error: no such object: <id>"; older ones "Error: No such object: <id>" or the daemon's
# "Error response from daemon: No such container: <id>".
_NO_SUCH_CONTAINER = re.compile(
    r"^(?:error|error response from daemon): no such (?:object|container): (?P<id>\S+)$", re.IGNORECASE
)

_FORBIDDEN_LONG_FLAGS = frozenset({"--all", "--volumes"})
_SHORT_FLAGS = re.compile(r"^-[A-Za-z]+(?:=.*)?$")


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
    def __init__(self, helper_image: str, binary: str = "docker", timeout_s: float = 600.0) -> None:
        self._image = helper_image
        self._bin = binary
        self._timeout = timeout_s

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
        sources: set[str] = set()
        inspected: set[str] = set()
        for _ in range(_MOUNT_SCAN_ROUNDS):
            listed = self._list_containers()
            new = [cid for cid in listed if cid not in inspected]
            if not new:
                return sources
            sources |= self._inspect_mounts(new)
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

    def _inspect_mounts(self, ids: list[str]) -> set[str]:
        remaining = list(ids)
        while remaining:
            try:
                done = subprocess.run(
                    # `--type container`: an id can never resolve to an image, network or volume of the same name.
                    [self._bin, "inspect", "--type", "container", "--format", _MOUNTS_FORMAT, *remaining],
                    capture_output=True,
                    text=True,
                    timeout=self._timeout,
                    check=False,
                )
            except (subprocess.TimeoutExpired, OSError) as exc:
                raise MountScanError(f"docker inspect could not run: {type(exc).__name__}: {exc}") from exc
            if done.returncode == 0:
                return {line for line in done.stdout.splitlines() if line.startswith("/")}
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

    def dangling_images_reclaimable(self) -> int:
        ids = self._run("image", "ls", "--filter", "dangling=true", "--quiet").split()
        if not ids:
            return 0
        out = self._run("image", "inspect", "--format", "{{.Size}}", *ids)
        return sum(int(line) for line in out.split())

    def build_cache_reclaimable(self) -> int:
        for line in self._run("system", "df", "--format", "{{json .}}").splitlines():
            row = json.loads(line)
            if row["Type"] == "Build Cache":
                return parse_size(row["Reclaimable"])
        raise RuntimeError("docker system df reported no Build Cache row")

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

    def prune_dangling_images(self) -> int:
        return self._reclaimed(self._run("image", "prune", "--force"))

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
