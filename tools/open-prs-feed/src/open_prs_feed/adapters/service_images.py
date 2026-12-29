"""Service specs from a Swarm manager over SSH, and digest lists of private registries through gcloud."""

from __future__ import annotations

import re
import shlex
from collections.abc import Sequence

from open_prs_feed.adapters.process import CommandRunner, tail
from open_prs_feed.domain.errors import MalformedSourceError, SourceUnavailableError

_FORMAT = (
    "{{.ID}} {{with .Spec}}{{with .TaskTemplate.ContainerSpec}}{{.Image}}{{end}}{{end}}"
    "{{with .PreviousSpec}}{{with .TaskTemplate.ContainerSpec}} {{.Image}}{{end}}{{end}}"
)
# `set -e` and a listing kept in a variable: a failed listing or inspect ends the script, never a shorter answer.
_SCRIPT = (
    "set -eu; ids=$(docker service ls --quiet); [ -n \"$ids\" ]; "
    f"echo \"count $(echo \"$ids\" | wc -l)\"; docker service inspect --format {shlex.quote(_FORMAT)} $ids"
)
_REF = re.compile(r"^[A-Za-z0-9][\w./:@-]*$")
_LISTED = re.compile(r"^(?P<repo>[A-Za-z0-9][\w./:-]*)\t(?P<digest>sha256:[0-9a-f]{64})$")


class SwarmServiceImages:
    def __init__(self, runner: CommandRunner, ssh_command: Sequence[str], manager: str, timeout_s: float) -> None:
        self._runner = runner
        self._ssh = list(ssh_command)
        self._manager = manager
        self._timeout_s = timeout_s

    def service_images(self) -> tuple[int, set[str]]:
        """(number of services, image references of every current and previous spec), or a FeedError."""
        argv = [*self._ssh, "-o", "BatchMode=yes", self._manager, f"sh -c {shlex.quote(_SCRIPT)}"]
        lines = _output(self._runner, argv, self._timeout_s, "the service list").splitlines()
        if not lines or not re.fullmatch(r"count +\d+", lines[0]):
            raise MalformedSourceError("the service list has no count line")
        count = int(lines[0].split()[1])
        refs: set[str] = set()
        for line in lines[1:]:
            _, *images = line.split()
            if not 1 <= len(images) <= 2 or not all(_REF.match(i) for i in images):
                raise MalformedSourceError("a service has no readable image reference")
            refs.update(images)
        if count == 0 or len(lines) - 1 != count:
            raise MalformedSourceError(f"{len(lines) - 1} service specs for {count} listed services")
        return count, refs


class GcloudRegistry:
    def __init__(self, runner: CommandRunner, gcloud_command: Sequence[str], timeout_s: float) -> None:
        self._runner = runner
        self._gcloud = list(gcloud_command)
        self._timeout_s = timeout_s

    def digests(self, repository: str) -> set[str]:
        """`image@sha256:...` of every version the Artifact Registry repository serves now, or a FeedError."""
        argv = [
            *self._gcloud, "artifacts", "docker", "images", "list", repository,
            "--format=value[separator='\t'](package,version)", "--quiet",
        ]  # fmt: skip
        found: set[str] = set()
        for line in _output(self._runner, argv, self._timeout_s, "a registry listing").splitlines():
            match = _LISTED.match(line.strip())
            if match is None:
                raise MalformedSourceError("a registry listing row is not `image<TAB>digest`")
            found.add(f"{match['repo']}@{match['digest']}")
        if not found:
            raise MalformedSourceError("a registry listing is empty")
        return found


def _output(runner: CommandRunner, argv: list[str], timeout_s: float, what: str) -> str:
    try:
        res = runner.run(argv, None, timeout_s)
    except FileNotFoundError as exc:
        raise SourceUnavailableError(f"{argv[0]} not found while reading {what}") from exc
    except TimeoutError as exc:
        raise SourceUnavailableError(f"reading {what}: {exc}") from exc
    if res.returncode != 0:
        raise SourceUnavailableError(f"reading {what} exited {res.returncode}: {tail(res.stderr) or '(no stderr)'}")
    return res.stdout.decode("utf-8", errors="strict")
