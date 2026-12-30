"""Swarm task containers of this node through the Docker CLI, and the check that their logs reached Loki."""

from __future__ import annotations

import json
import re
import subprocess
import threading
from datetime import datetime
from urllib.parse import urlencode

from pydantic import ValidationError

from node_retention.domain.errors import TaskLookupError
from node_retention.domain.protection import ProtectedData
from node_retention.domain.tasks import CONTAINER_ID_PATTERN, TaskContainer

_ID = re.compile(CONTAINER_ID_PATTERN)
_SERVICE, _TASK = "com.docker.swarm.service.id", "com.docker.swarm.task.id"
_FORMAT = (
    '{"id":{{json .Id}},"name":{{json .Name}},"created":{{json .Created}},"state":{{json .State}},'
    '"labels":{{json .Config.Labels}}}'
)
_GONE = re.compile(r"no such (?:object|container)", re.IGNORECASE)
_LOG_WINDOW_NS = 1_000_000_000


def _when(text: object) -> float | None:
    """Docker's time as a timestamp; its zero time means "never"."""
    if not isinstance(text, str) or text.startswith("0001-"):
        return None
    return datetime.fromisoformat(re.sub(r"(\.\d{6})\d+", r"\1", text)).timestamp()


def _nanoseconds(text: str) -> int:
    """An RFC 3339 log time without losing nanoseconds, which is the precision the log store keeps."""
    whole, _, rest = text.removesuffix("Z").partition(".")
    return int(datetime.fromisoformat(f"{whole}+00:00").timestamp()) * 10**9 + int(rest.ljust(9, "0")[:9] or 0)


def _stamp(line: str) -> int:
    return _nanoseconds(line.split(" ", 1)[0])


class DockerTasks:
    def __init__(
        self, helper_image: str, log_service: str | None, protected: ProtectedData, binary: str = "docker", timeout_s: float = 60.0
    ) -> None:
        self._protected = protected
        self._image = helper_image
        self._log_service = log_service
        self._bin = binary
        self._timeout = timeout_s

    def _call(self, *args: str) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(
                [self._bin, *args], capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=self._timeout, check=False,
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            raise TaskLookupError(f"docker {args[0]} could not run ({type(exc).__name__})") from exc

    def _checked(self, *args: str) -> str:
        done = self._call(*args)
        if done.returncode != 0:
            raise TaskLookupError(f"docker {args[0]} failed ({done.returncode}): {done.stderr.strip()[-200:]}")
        return done.stdout

    def containers(self) -> list[TaskContainer]:
        ids = self._checked("ps", "-aq", "--no-trunc", "--filter", f"label={_TASK}").split()
        found = (self._inspect(cid) for cid in ids)
        return [task for task in found if task is not None]

    def _inspect(self, container_id: str) -> TaskContainer | None:
        """The container, or None when it was removed since the listing."""
        done = self._call("inspect", "--type", "container", "--format", _FORMAT, container_id)
        if done.returncode != 0:
            if _GONE.search(done.stderr):
                return None
            raise TaskLookupError(f"docker inspect failed ({done.returncode}): {done.stderr.strip()[-200:]}")
        try:
            row = json.loads(done.stdout)
            state, created = row["state"], _when(row["created"])
            if created is None:
                raise ValueError("no creation time")
            return TaskContainer(
                container_id=row["id"],
                name=row["name"].removeprefix("/"),
                service_id=row["labels"][_SERVICE],
                task_id=row["labels"][_TASK],
                status=state["Status"],
                health=(state.get("Health") or {}).get("Status"),
                exit_code=state["ExitCode"],
                created_at=created,
                started_at=_when(state["StartedAt"]),
                finished_at=_when(state["FinishedAt"]),
            )
        except (ValueError, KeyError, TypeError, ValidationError):
            raise TaskLookupError("docker inspect returned an unexpected container record") from None

    def writable_bytes(self, container_id: str) -> int:
        done = self._call("inspect", "--size", "--type", "container", "--format", "{{.SizeRw}}", container_id)
        text = done.stdout.strip()
        return int(text) if done.returncode == 0 and text.isdigit() else 0

    def protected_file(self, container_id: str) -> str | None:
        """Listed data that the container wrote outside a volume: a file by its name, or anything in a listed folder. Sizes
        are not known here."""
        done = self._call("diff", container_id)
        if done.returncode != 0:
            return "its changed files could not be listed"
        for line in done.stdout.splitlines():
            kind, _, path = line.partition(" ")
            found = self._protected.folder(path) or self._protected.file(path, None)
            if kind in ("A", "C") and found is not None:
                return f"it holds {found}"
        return None

    def logs_kept(self, container_id: str) -> bool:
        """True when the container never logged, or the store holds both its first and its last line: same container, same
        nanosecond. Lines the shipper lost in between cannot be seen here."""
        if not self._log_service:
            return False
        last = self._call("logs", "--timestamps", "--tail", "1", container_id)
        if last.returncode != 0:
            return False
        lines = [line for line in (last.stdout + last.stderr).splitlines() if line.strip()]
        if not lines:
            return True
        first = self._first_line(container_id)
        try:
            newest, oldest = max(map(_stamp, lines)), _stamp(first)
        except ValueError:
            return False
        store = self._checked(
            "ps", "-q", "--filter", f"label=com.docker.swarm.service.name={self._log_service}", "--filter", "status=running"
        ).split()
        return bool(store) and all(self._stored(store[0], container_id, at) for at in {oldest, newest})

    def _first_line(self, container_id: str) -> str:
        """The first log line; the rest of a long log is not read."""
        try:
            with subprocess.Popen(
                [self._bin, "logs", "--timestamps", container_id], stdout=subprocess.PIPE, stderr=subprocess.STDOUT
            ) as reader:
                # A stalled daemon would block the read for ever: killing the reader ends it.
                expired = threading.Event()
                timer = threading.Timer(self._timeout, lambda: (expired.set(), reader.kill()))
                timer.start()
                try:
                    line = reader.stdout.readline(65536) if reader.stdout is not None else b""
                finally:
                    timer.cancel()
                    reader.kill()
        except OSError as exc:
            raise TaskLookupError(f"docker logs could not run ({type(exc).__name__})") from exc
        if expired.is_set():
            raise TaskLookupError("docker logs did not answer in time")
        return line.decode("utf-8", errors="replace")

    def _stored(self, store: str, container_id: str, at: int) -> bool:
        query = urlencode({
            "query": f'{{job="docker"}} |= "{container_id}"', "start": at, "end": at + _LOG_WINDOW_NS,
            "limit": 1000, "direction": "forward",
        })
        # The store publishes no host port, so a short-lived helper asks it from inside its own network namespace.
        answer = self._call(
            "run", "--rm", "--network", f"container:{store}", self._image,
            "wget", "-q", "-T", "20", "-O", "-", f"http://127.0.0.1:3100/loki/api/v1/query_range?{query}",
        )
        if answer.returncode != 0:
            return False
        try:
            return any(
                int(when) == at and json.loads(line).get("container_id") == container_id
                for stream in json.loads(answer.stdout)["data"]["result"] for when, line in stream["values"]
            )
        except (ValueError, KeyError, TypeError, AttributeError):
            return False

    def remove(self, container_id: str) -> bool:
        """`docker rm <id>`: without force it refuses a running container, and without `-v` every volume stays."""
        if not _ID.fullmatch(container_id):
            raise TaskLookupError("a container is removed by its full id only")
        self._checked("rm", container_id)
        return self._inspect(container_id) is None
