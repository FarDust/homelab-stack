"""Release ComfyUI's models after an idle period; decided in docs/adr/comfyui_idle_release_adr.md."""

from __future__ import annotations

import http.client
import json
import logging
import os
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

LOG = logging.getLogger("comfy-idle-release")
MIB = 1024 * 1024


class ComfyUnavailable(Exception):
    """ComfyUI did not answer; expected while its task restarts or its node is away."""


@dataclass(frozen=True)
class Snapshot:
    """What one poll observed."""

    queued: int
    last_job: str | None
    torch_vram_bytes: int


class Comfy(Protocol):
    """The ComfyUI operations the policy needs."""

    def snapshot(self) -> Snapshot:
        """Read queue, latest finished job and the VRAM torch holds."""

    def release(self) -> None:
        """Ask ComfyUI to unload its models and free cached memory."""


class HttpComfy:
    """ComfyUI over its HTTP API."""

    def __init__(self, base_url: str, timeout_s: float = 10.0) -> None:
        """Bind the client to one ComfyUI base URL."""
        self._base = base_url.rstrip("/")
        self._timeout = timeout_s

    def _call(self, path: str, body: dict[str, bool] | None = None) -> bytes:
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(  # noqa: S310 - fixed http base URL from the stack file
            self._base + path, data=data, headers={"Content-Type": "application/json"}
        )
        try:
            with urllib.request.urlopen(request, timeout=self._timeout) as response:  # noqa: S310
                return response.read()
        except (urllib.error.URLError, OSError, http.client.HTTPException) as error:
            raise ComfyUnavailable(f"{path}: {error}") from error

    def _read(self, path: str) -> dict:
        body = self._call(path)
        try:
            return json.loads(body)
        except json.JSONDecodeError as error:
            raise ComfyUnavailable(f"{path}: answer is not JSON") from error

    def snapshot(self) -> Snapshot:
        """Read the state; a missing field raises KeyError instead of looking idle."""
        queue = self._read("/queue")
        history = self._read("/history?max_items=1")
        stats = self._read("/system_stats")
        return Snapshot(
            queued=len(queue["queue_running"]) + len(queue["queue_pending"]),
            last_job=next(iter(history), None),
            torch_vram_bytes=sum(device["torch_vram_total"] for device in stats["devices"]),
        )

    def release(self) -> None:
        """Use ComfyUI's own unload endpoint."""
        self._call("/free", {"unload_models": True, "free_memory": True})


class IdleRelease:
    """Release models once per idle period of the stated length."""

    def __init__(
        self, comfy: Comfy, idle_s: float, min_vram_bytes: int, clock: Callable[[], float]
    ) -> None:
        """Start with a full idle period ahead, so a restart of this service never cuts one short."""
        self._comfy = comfy
        self._idle_s = idle_s
        self._min_vram = min_vram_bytes
        self._clock = clock
        self._last_job: str | None = None
        self._active_at = clock()
        self._requested = False

    def step(self) -> bool:
        """Poll once; return True when a release was requested. An outage restarts the period."""
        now = self._clock()
        try:
            return self._poll(now)
        except ComfyUnavailable:
            self._active_at = now
            self._requested = False
            raise

    def _poll(self, now: float) -> bool:
        seen = self._comfy.snapshot()
        if seen.queued or seen.last_job != self._last_job:
            self._last_job = seen.last_job
            self._active_at = now
            self._requested = False
            return False
        if seen.torch_vram_bytes < self._min_vram:
            if self._requested:
                LOG.info("released: torch now holds %d MiB", seen.torch_vram_bytes // MIB)
                self._requested = False
            return False
        if now - self._active_at < self._idle_s:
            return False
        if self._requested:
            LOG.error("release had no effect: torch holds %d MiB", seen.torch_vram_bytes // MIB)
        LOG.info(
            "idle %.0f s with %d MiB in torch: requesting release",
            now - self._active_at,
            seen.torch_vram_bytes // MIB,
        )
        self._comfy.release()
        self._requested = True
        self._active_at = now  # an ineffective release is retried after another full idle period
        return True


def main() -> None:
    """Run the poll loop with the settings of the stack file."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    idle_s = float(os.environ["COMFY_IDLE_RELEASE_S"])
    poll_s = float(os.environ["COMFY_IDLE_POLL_S"])
    policy = IdleRelease(
        HttpComfy(os.environ["COMFY_URL"]),
        idle_s,
        int(os.environ["COMFY_IDLE_MIN_VRAM_MIB"]) * MIB,
        time.monotonic,
    )
    heartbeat = Path(os.environ["COMFY_IDLE_HEARTBEAT"])
    LOG.info("watching %s: release after %.0f s idle", os.environ["COMFY_URL"], idle_s)
    available = True
    while True:
        try:
            policy.step()
            if not available:
                LOG.info("ComfyUI answers again")
            available = True
        except ComfyUnavailable as error:
            if available:
                LOG.warning("ComfyUI unavailable: %s", error)
            available = False
        heartbeat.touch()
        time.sleep(poll_s)


if __name__ == "__main__":
    main()
