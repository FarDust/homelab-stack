"""Decision ledger: JSONL file (node job-ledger fallback) plus one JSON line on stdout for the journal."""

import json
import sys
from pathlib import Path


class JsonlLedger:
    def __init__(self, path: Path) -> None:
        self._path = path

    def record(self, row: dict[str, object]) -> None:
        line = json.dumps(row, sort_keys=True)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._path.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
        print(line, file=sys.stdout, flush=True)
