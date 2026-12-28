"""Bounded lsof command; namespace evidence is supplied by the separate procfs adapter."""

import subprocess
from pathlib import Path

from node_retention.application.handle_scan import LsofObservation


class LsofCommand:
    def inspect(self, path: Path) -> LsofObservation:
        try:
            result = subprocess.run(["lsof", "-Fpcfn", "+D", str(path)], capture_output=True, text=True,
                                    encoding="utf-8", errors="surrogateescape", timeout=30, check=False)
        except subprocess.TimeoutExpired as exc:
            output = exc.stdout
            partial = output.decode("utf-8", errors="surrogateescape") if isinstance(output, bytes) else output
            return LsofObservation(124, partial if partial is not None else "", "handle scan timed out; coverage incomplete")
        return LsofObservation(result.returncode, result.stdout, result.stderr)
