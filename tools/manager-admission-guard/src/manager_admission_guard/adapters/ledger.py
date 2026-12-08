"""Decision ledger: JSONL file (node job-ledger fallback) plus one JSON line on stdout for the journal."""

import json
import sys
from pathlib import Path


class LedgerError(RuntimeError):
    """A decision could not be written to the ledger."""


class JsonlLedger:
    def __init__(self, path: Path) -> None:
        self._path = path

    def record(self, row: dict[str, object]) -> None:
        line = json.dumps(row, sort_keys=True)
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with self._path.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        except OSError as exc:
            raise LedgerError(f"{self._path}: {type(exc).__name__}: {exc}") from exc
        print(line, file=sys.stdout, flush=True)
