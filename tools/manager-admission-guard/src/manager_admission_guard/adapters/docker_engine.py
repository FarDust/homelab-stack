"""Docker Engine adapter (docker SDK low-level APIClient)."""

from collections.abc import Iterator
from typing import Protocol

from docker.errors import APIError, DockerException, NotFound
from requests import RequestException
from urllib3.exceptions import HTTPError as Urllib3Error

from manager_admission_guard.application.guard import EngineError
from manager_admission_guard.domain.policy import Caps, RunningContainer, StartedContainer

CPU_PERIOD_US = 100_000
# docker-py wraps HTTP status errors only; timeouts and connection errors arrive as requests exceptions.
TRANSPORT_ERRORS = (DockerException, RequestException, OSError)


class DockerApi(Protocol):
    def events(self, *, since: int, decode: bool, filters: dict[str, str]) -> Iterator[dict[str, object]]: ...
    def inspect_container(self, container: str) -> dict[str, object]: ...
    def containers(self, *, filters: dict[str, str]) -> list[dict[str, object]]: ...
    def update_container(self, container: str, **kwargs: int) -> dict[str, object]: ...
    def stop(self, container: str, timeout: int) -> None: ...


def _event_container_id(event: dict[str, object]) -> str:
    """Engine API 1.52 dropped the legacy top-level ``id``; ``Actor.ID`` is present in every version."""
    actor = event.get("Actor")
    container_id = actor.get("ID") if isinstance(actor, dict) else None
    if not isinstance(container_id, str) or not container_id:
        raise EngineError("container start event without Actor.ID")
    return container_id


def _labels(value: object, where: str) -> dict[str, str]:
    if value is None:  # the Engine reports a container without labels as null
        return {}
    if not isinstance(value, dict):
        raise EngineError(f"{where}: Labels is not a mapping")
    return {str(k): str(v) for k, v in value.items()}


class DockerEngine:
    def __init__(self, api: DockerApi, stop_timeout_s: int = 10) -> None:
        self._api = api
        self._stop_timeout_s = stop_timeout_s

    def started_ids(self, since: float) -> Iterator[str]:
        try:
            stream = self._api.events(since=int(since), decode=True, filters={"type": "container", "event": "start"})
            for event in stream:
                yield _event_container_id(event)
        except (*TRANSPORT_ERRORS, Urllib3Error, ValueError) as exc:  # a cut or truncated stream (dockerd restart)
            raise EngineError(f"Docker event stream failed ({type(exc).__name__})") from exc

    def _inspect(self, container_id: str) -> dict[str, object] | None:
        try:
            return self._api.inspect_container(container_id)
        except NotFound:
            return None
        except TRANSPORT_ERRORS as exc:
            raise EngineError(f"inspect {container_id[:12]} failed ({type(exc).__name__})") from exc

    def describe(self, container_id: str) -> StartedContainer | None:
        data = self._inspect(container_id)
        if data is None:
            return None
        try:
            config = data["Config"]
            host = data["HostConfig"]
            return StartedContainer(
                id=str(data["Id"]),
                name=str(data["Name"]).lstrip("/"),
                image=str(config["Image"]),
                labels=_labels(config["Labels"], f"inspect {container_id[:12]}"),
                memory_bytes=int(host["Memory"]),
                nano_cpus=int(host["NanoCpus"]),
                cpu_shares=int(host["CpuShares"]),
                cpu_quota=int(host["CpuQuota"]),
                cpu_period=int(host["CpuPeriod"]),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise EngineError(f"inspect {container_id[:12]} returned an unexpected shape ({exc!r})") from exc

    def running(self) -> list[RunningContainer]:
        try:
            rows = self._api.containers(filters={"status": "running"})
        except TRANSPORT_ERRORS as exc:
            raise EngineError(f"container list failed ({type(exc).__name__})") from exc
        result: list[RunningContainer] = []
        for row in rows:
            names = row.get("Names")
            if not isinstance(names, list) or not names or "Id" not in row:
                raise EngineError("container list row without Id or Names")
            name = str(names[0]).lstrip("/")
            result.append(RunningContainer(str(row["Id"]), name, _labels(row.get("Labels"), f"list {name}")))
        return result

    def _gone(self, container_id: str) -> bool:
        data = self._inspect(container_id)
        if data is None:
            return True
        state = data.get("State")
        if not isinstance(state, dict) or not isinstance(state.get("Running"), bool):
            raise EngineError(f"inspect {container_id[:12]}: State.Running missing")
        return not state["Running"]

    def apply_caps(self, container_id: str, caps: Caps) -> None:
        kwargs: dict[str, int] = {
            "cpu_shares": caps.cpu_shares,
            "mem_limit": caps.memory_bytes,
            "memswap_limit": caps.memory_bytes,
        }
        if caps.nano_cpus:
            kwargs["cpu_period"] = CPU_PERIOD_US
            kwargs["cpu_quota"] = caps.nano_cpus * CPU_PERIOD_US // 1_000_000_000
        try:
            result = self._api.update_container(container_id, **kwargs)
        except NotFound:
            return
        except APIError as exc:
            # A finished --rm job answers 409 or 500 "marked for removal"; only a container still running is a failure.
            if self._gone(container_id):
                return
            raise EngineError(f"update {container_id[:12]} failed ({exc})") from exc
        except TRANSPORT_ERRORS as exc:
            raise EngineError(f"update {container_id[:12]} failed ({type(exc).__name__})") from exc
        warnings = result.get("Warnings") if isinstance(result, dict) else None
        if warnings:
            raise EngineError(f"update {container_id[:12]} returned warnings: {warnings}")
        self._verify_caps(container_id, kwargs)

    def _verify_caps(self, container_id: str, kwargs: dict[str, int]) -> None:
        data = self._inspect(container_id)
        if data is None:
            return
        host = data.get("HostConfig")
        if not isinstance(host, dict):
            raise EngineError(f"verify {container_id[:12]}: inspect without HostConfig")
        expected = {
            "Memory": kwargs["mem_limit"],
            "MemorySwap": kwargs["memswap_limit"],
            "CpuShares": kwargs["cpu_shares"],
        }
        if "cpu_quota" in kwargs:
            expected["CpuQuota"] = kwargs["cpu_quota"]
        wrong = {key: host.get(key) for key, value in expected.items() if host.get(key) != value}
        if wrong:
            raise EngineError(f"verify {container_id[:12]}: limits not applied, Engine reports {wrong}")

    def refuse(self, container_id: str) -> None:
        try:
            self._api.stop(container_id, timeout=self._stop_timeout_s)
        except NotFound:
            return
        except APIError as exc:
            # A finished --rm job answers 409 or 500 "marked for removal"; only a container still running is a failure.
            if self._gone(container_id):
                return
            raise EngineError(f"stop {container_id[:12]} failed ({exc})") from exc
        except TRANSPORT_ERRORS as exc:
            raise EngineError(f"stop {container_id[:12]} failed ({type(exc).__name__})") from exc
