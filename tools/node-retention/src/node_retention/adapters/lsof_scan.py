"""Bounded lsof adapter and conservative namespace coverage default."""

import subprocess
from pathlib import Path

from node_retention.application.handle_scan import LsofObservation


class LsofCommand:
    def inspect(self, path: Path) -> LsofObservation:
        try:
            result = subprocess.run(["lsof", "-Fpcfn", "+D", str(path)], capture_output=True, text=True,
                                    timeout=30, check=False)
        except subprocess.TimeoutExpired as exc:
            raise TimeoutError("handle scan timed out") from exc
        return LsofObservation(result.returncode, result.stdout, result.stderr)


class UnverifiedNamespace:
    def complete(self) -> bool:
        return False
