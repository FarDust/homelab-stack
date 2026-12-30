"""What one test run created in Docker.

Every container, volume and network gets a label with the prefix and a random run id. The label alone decides what the
cleanup removes; a name never does.
"""

import secrets
import socket
import subprocess
import sys
import time
from collections.abc import Iterable
from pathlib import Path

LABEL = "opengym-testkit.run"
LISTS = {"container": ["ps", "-a"], "network": ["network", "ls"], "volume": ["volume", "ls"]}
OUTPUT_LIMIT = 3000


def docker(*args: str, check: bool = True, stdin: str | None = None) -> str:
    done = subprocess.run(["docker", *args], capture_output=True, text=True, check=False, input=stdin)
    if check and done.returncode != 0:
        text = (done.stderr + done.stdout)[-OUTPUT_LIMIT:]
        raise RuntimeError(f"docker {' '.join(args[:4])} failed ({done.returncode}): {text}")
    return done.stdout.strip()


def limit(memory: str) -> list[str]:
    """A memory limit without swap."""
    return ["--memory", memory, "--memory-swap", memory]


class Owned:
    """The resources of one run. The network has the name of the prefix, the others start with `<prefix>-`."""

    def __init__(self, prefix: str) -> None:
        self.prefix = prefix
        self.label = f"{LABEL}={prefix}.{secrets.token_hex(8)}"
        self.flags = ["--label", self.label]

    def require_free_names(self, containers: Iterable[str], volumes: Iterable[str] = ()) -> None:
        """Stops before anything is created when a needed name is taken. Existing resources are only listed."""
        needed = {"container": set(containers), "network": {self.prefix}, "volume": set(volumes)}
        taken, others = [], []
        for kind, names in needed.items():
            field = "Names" if kind == "container" else "Name"
            for line in docker(*LISTS[kind], "--format", f'{{{{.{field}}}}}|{{{{.Label "{LABEL}"}}}}').splitlines():
                found, _, run = line.partition("|")
                for name in found.split(","):
                    text = f"{kind} {name} ({f'from run {run}' if run else 'no label of this test'})"
                    if name in names:
                        taken.append(text)
                    elif name.startswith(f"{self.prefix}-"):
                        others.append(text)
        if others:
            print("Already there, left alone: " + ", ".join(others), file=sys.stderr)
        if taken:
            raise RuntimeError(
                f"names this test needs are taken: {', '.join(taken)}. Nothing was created or changed. "
                "Use another --prefix, or check who owns them"
            )

    def create_network(self) -> None:
        docker("network", "create", *self.flags, self.prefix)  # Docker refuses a second one

    def create_volume(self, name: str) -> None:
        docker("volume", "create", *self.flags, name)
        # Docker answers with the existing volume, unchanged, when the name was taken in the meantime.
        found = docker("volume", "inspect", "-f", f'{{{{index .Labels "{LABEL}"}}}}', name)
        if f"{LABEL}={found}" != self.label:
            raise RuntimeError(f"volume {name} already existed and is not from this run; it was left alone")

    def remove_all(self) -> list[str]:
        """Removes what carries this run's label, found with Docker's own filter. Returns what is still there."""
        left = []
        for kind, remove in (
            ("container", ["rm", "-f", "-v"]),  # -v: only the unnamed volumes of these containers
            ("network", ["network", "rm"]),
            ("volume", ["volume", "rm"]),
        ):
            try:
                left += [f"{kind} {item}" for item in self._remove(kind, remove)]
            except RuntimeError as exc:  # an unreadable list is not an empty list
                left.append(f"{kind}: {exc}")
        return left

    def _labelled(self, kind: str) -> list[str]:
        return docker(*LISTS[kind], "-q", "--filter", f"label={self.label}").split()

    def _remove(self, kind: str, remove: list[str]) -> list[str]:
        for _ in range(5):  # Docker can still be finishing the removal of a stopped `--rm` container
            mine = self._labelled(kind)
            if not mine:
                return []
            if kind == "network" and Path("/.dockerenv").exists():
                docker("network", "disconnect", mine[0], socket.gethostname(), check=False)
            docker(*remove, *mine, check=False)
            time.sleep(0.2)
        return self._labelled(kind)
