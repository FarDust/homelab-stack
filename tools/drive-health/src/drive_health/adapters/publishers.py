"""Atomic textfile publication: local file on Linux, or into a running WSL guest from the Windows host."""

from __future__ import annotations

import shlex
import subprocess
from collections.abc import Callable
from pathlib import Path

from prometheus_client import CollectorRegistry, generate_latest, write_to_textfile

from drive_health.domain.models import DriveHealthError

Runner = Callable[..., subprocess.CompletedProcess[bytes]]
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class LocalTextfile:
    def __init__(self, path: Path) -> None:
        self._path = path

    def publish(self, registry: CollectorRegistry) -> None:
        try:
            write_to_textfile(str(self._path), registry)
            self._path.chmod(0o644)
        except OSError as exc:
            raise DriveHealthError(f"cannot write {self._path}: {exc}") from exc


class WslTextfile:
    """Never starts WSL: a stopped distro is an explicit skip."""

    def __init__(self, distro: str, path: str, timeout_s: float, runner: Runner = subprocess.run) -> None:
        self._distro, self._path, self._timeout, self._run = distro, path, timeout_s, runner
        self.skipped = False

    def _exec(self, argv: list[str], what: str, stdin: bytes | None = None) -> bytes:
        try:
            done = self._run(
                argv, input=stdin, capture_output=True, timeout=self._timeout, check=False, creationflags=_NO_WINDOW
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            raise DriveHealthError(f"{what} failed ({type(exc).__name__}); check the WSL service") from exc
        if done.returncode != 0:
            raise DriveHealthError(f"{what} exited {done.returncode}; check WSL and the collector directory")
        return done.stdout

    def publish(self, registry: CollectorRegistry) -> None:
        raw = self._exec(["wsl.exe", "--list", "--running", "--quiet"], "wsl --list --running")
        running = raw.decode("utf-16-le" if b"\x00" in raw else "utf-8", errors="replace").lstrip("﻿")
        if self._distro.lower() not in {line.strip().lower() for line in running.splitlines()}:
            self.skipped = True
            return
        tmp = shlex.quote(self._path + ".tmp")
        script = f"cat > {tmp} && chmod 0644 {tmp} && mv {tmp} {shlex.quote(self._path)}"
        argv = ["wsl.exe", "-d", self._distro, "-u", "root", "--", "sh", "-c", script]
        self._exec(argv, f"textfile write in {self._distro!r}", generate_latest(registry))
