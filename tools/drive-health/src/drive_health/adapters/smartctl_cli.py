"""Read-only `smartctl` calls. `--nocheck standby` keeps sleeping disks asleep; no self-test is ever started."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from typing import Any

from drive_health.domain.models import DriveHealthError

Runner = Callable[..., subprocess.CompletedProcess[bytes]]
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_FATAL_EXIT_BITS = 0b11  # bit 0: bad command line, bit 1: device open failed or in low-power mode


class SmartctlSource:
    def __init__(self, binary: str, timeout_s: float, runner: Runner = subprocess.run) -> None:
        self._binary, self._timeout, self._run = binary, timeout_s, runner

    def _json(self, *args: str) -> tuple[int, dict[str, Any]]:
        argv = [self._binary, "--json", *args]
        try:
            done = self._run(argv, capture_output=True, timeout=self._timeout, check=False, creationflags=_NO_WINDOW)
        except subprocess.TimeoutExpired as exc:
            raise DriveHealthError(f"smartctl {' '.join(args)} timed out after {self._timeout:.0f}s") from exc
        except OSError as exc:
            raise DriveHealthError(f"cannot run {self._binary!r} ({exc}); install smartmontools") from exc
        try:
            return done.returncode, json.loads(done.stdout.decode("utf-8", errors="replace"))
        except json.JSONDecodeError as exc:
            raise DriveHealthError(f"smartctl {' '.join(args)} exited {done.returncode} without JSON") from exc

    def scan(self) -> list[tuple[str, str]]:
        code, document = self._json("--scan")
        if code != 0:
            raise DriveHealthError(f"smartctl --scan exited {code}")
        return [(entry["name"], entry["type"]) for entry in document.get("devices", [])]

    def read(self, device: str, device_type: str) -> dict[str, Any] | None:
        # Linux scans list SATA disks as "scsi"; forcing that type skips SAT autodetection and hides every attribute.
        forced = [] if device_type == "scsi" else ["--device", device_type]
        code, document = self._json("--xall", "--nocheck", "standby", *forced, device)
        if code & _FATAL_EXIT_BITS:
            messages = " ".join(m["string"] for m in document.get("smartctl", {}).get("messages", []))
            if "STANDBY" in messages or "SLEEP" in messages:
                return None
            raise DriveHealthError(f"smartctl exited {code}: {messages or 'device could not be opened'}")
        return document
