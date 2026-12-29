"""Host I/O pressure from the kernel's PSI file."""

from __future__ import annotations

import re
import time
from pathlib import Path

_FULL = re.compile(r"^full avg10=(\d{1,3}\.\d{2}) ", re.MULTILINE)


class ProcIoPressure:
    def __init__(self, path: Path = Path("/proc/pressure/io")) -> None:
        self._path = path

    def full_avg10(self) -> float | None:
        try:
            match = _FULL.search(self._path.read_text(encoding="ascii"))
        except (OSError, UnicodeDecodeError):
            return None
        return float(match.group(1)) if match else None

    def settle(self, seconds: float) -> None:
        time.sleep(seconds)
