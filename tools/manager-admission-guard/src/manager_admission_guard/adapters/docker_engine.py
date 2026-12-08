"""Docker Engine adapter (docker SDK low-level APIClient)."""

from collections.abc import Iterator
from typing import Protocol

from docker.errors import DockerException, NotFound

from manager_admission_guard.application.guard import EngineError
from manager_admission_guard.domain.policy import Caps, StartedContainer, is_adhoc

CPU_PERIOD_US = 100_000


class DockerApi(Protocol):
    def events(self, *, decode: bool, filters: dict[str, str]) -> Iterator[dict[str, object]]: ...
    def inspect_container(self, container: str) -> dict[str, object]: ...
    def containers(self, *, filters: dict[str, str]) -> list[dict[str, object]]: ...
    def update_container(self, container: str, **kwargs: int) -> object: ...
    def stop(self, container: str, timeout: int) -> None: ...


def _event_container_id(event: dict[str, object]) -> str:
    """Engine API 1.52 dropped the legacy top-level ``id``; ``Actor.ID`` is present in every version."""
    actor = event.get("Actor")
    container_id = actor.get("ID") if isinstance(actor, dict) else None
    if not isinstance(container_id, str) or not container_id:
        raise EngineError("container start event without Actor.ID")
    return container_id


class DockerEngine:
    def __init__(self, api: DockerApi, stop_timeout_s: int = 10) -> None:
        self._api = api
        self._stop_timeout_s = stop_timeout_s

    def started_ids(self) -> Iterator[str]:
        try:
            for event in self._api.events(decode=True, filters={"type": "container", "event": "start"}):
                yield _event_container_id(event)
        except DockerException as exc:
            raise EngineError(f"Docker event stream failed ({type(exc).__name__})") from exc

    def describe(self, container_id: str) -> StartedContainer | None:
        try:
            data = self._api.inspect_container(container_id)
        except NotFound:
            return None
        except DockerException as exc:
            raise EngineError(f"inspect {container_id[:12]} failed ({type(exc).__name__})") from exc
        try:
            config = data["Config"]
            host = data["HostConfig"]
            return StartedContainer(
                id=str(data["Id"]),
                name=str(data["Name"]).lstrip("/"),
                image=str(config["Image"]),
                labels=dict(config["Labels"] or {}),
                memory_bytes=int(host["Memory"]),
                nano_cpus=int(host["NanoCpus"]),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise EngineError(f"inspect {container_id[:12]} returned an unexpected shape ({exc!r})") from exc

    def running_adhoc_names(self) -> list[str]:
        try:
            rows = self._api.containers(filters={"status": "running"})
        except DockerException as exc:
            raise EngineError(f"container list failed ({type(exc).__name__})") from exc
        names: list[str] = []
        for row in rows:
            labels = row.get("Labels") or {}
            if not isinstance(labels, dict):
                raise EngineError("container list row has non-mapping Labels")
            if is_adhoc(StartedContainer("", "", "", labels, 0, 0)):
                raw = row.get("Names") or [""]
                names.append(str(raw[0]).lstrip("/") if isinstance(raw, list) and raw else "")
        return names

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
            self._api.update_container(container_id, **kwargs)
        except NotFound:
            return
        except DockerException as exc:
            raise EngineError(f"update {container_id[:12]} failed ({type(exc).__name__}: {exc})") from exc

    def refuse(self, container_id: str) -> None:
        try:
            self._api.stop(container_id, timeout=self._stop_timeout_s)
        except NotFound:
            return
        except DockerException as exc:
            raise EngineError(f"stop {container_id[:12]} failed ({type(exc).__name__})") from exc
