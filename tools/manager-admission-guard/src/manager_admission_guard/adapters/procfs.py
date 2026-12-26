"""Read host pressure (PSI) and swap headroom from procfs."""

from pathlib import Path

from manager_admission_guard.domain.policy import HostSignals


class ProcfsError(RuntimeError):
    """A required procfs field is missing or malformed."""


def parse_psi_some_avg60(text: str, source: str) -> float:
    for line in text.splitlines():
        fields = line.split()
        if fields and fields[0] == "some":
            values = dict(item.split("=", 1) for item in fields[1:] if "=" in item)
            if "avg60" not in values:
                raise ProcfsError(f"{source}: 'some' line has no avg60")
            try:
                return float(values["avg60"])
            except ValueError as exc:
                raise ProcfsError(f"{source}: avg60 is not a number") from exc
    raise ProcfsError(f"{source}: no 'some' line")


def parse_swap_free_bytes(text: str, source: str) -> int:
    for line in text.splitlines():
        if line.startswith("SwapFree:"):
            parts = line.split()
            if len(parts) != 3 or parts[2] != "kB" or not parts[1].isdigit():
                raise ProcfsError(f"{source}: unexpected SwapFree line")
            return int(parts[1]) * 1024
    raise ProcfsError(f"{source}: no SwapFree field")


class ProcfsSignals:
    def __init__(self, root: Path = Path("/proc")) -> None:
        self._root = root

    def _read(self, relative: str) -> str:
        path = self._root / relative
        try:
            return path.read_text()
        except OSError as exc:
            raise ProcfsError(f"{path}: unreadable ({type(exc).__name__})") from exc

    def read(self) -> HostSignals:
        return HostSignals(
            cpu_some_avg60=parse_psi_some_avg60(self._read("pressure/cpu"), "pressure/cpu"),
            memory_some_avg60=parse_psi_some_avg60(self._read("pressure/memory"), "pressure/memory"),
            swap_free_bytes=parse_swap_free_bytes(self._read("meminfo"), "meminfo"),
        )
