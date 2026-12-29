"""Optional live canonical-parser parity gate; fixtures also run in hosted CI."""

import json
import os
import subprocess
from pathlib import Path

import pytest

from node_retention.domain.cache_marker import parse_cache_marker

CONTRACT = json.loads((Path(__file__).parent / "fixtures/jra_cache_marker_contract.json").read_text())
PYTHON = os.environ.get("NODE_RETENTION_JRA_PYTHON")
SCRIPT = """
import json, sys
from pathlib import Path
from jra_ledger.shmbudget.adapters.host import read_marker
from jra_ledger.shmbudget.domain import ShmBudgetError
try:
    marker = read_marker(Path(sys.argv[1]))
except ShmBudgetError:
    print(json.dumps({"error": True}))
else:
    print(json.dumps({"owner": marker.who, "release_requested": marker.release_requested}))
"""


@pytest.mark.skipif(PYTHON is None, reason="Canonical JRA interpreter provided in the integration gate")
@pytest.mark.parametrize("case", CONTRACT)
def test_against_canonical_jra_reader(tmp_path, case):
    (tmp_path / ".agent-cache").write_text(case["text"])
    completed = subprocess.run([PYTHON, "-I", "-c", SCRIPT, str(tmp_path)],
                               check=True, capture_output=True, text=True, timeout=10)
    canonical = json.loads(completed.stdout)
    try:
        marker = parse_cache_marker(case["text"])
        candidate = {"owner": marker.owner, "release_requested": marker.release_requested}
    except ValueError:
        candidate = {"error": True}
    assert canonical == candidate == {k: v for k, v in case.items() if k != "text"}
