from pathlib import Path

import pytest

DEPLOY = Path(__file__).resolve().parents[1] / "deploy"


@pytest.mark.parametrize("script", sorted(DEPLOY.glob("register-*-task.ps1")), ids=lambda p: p.name)
def test_a_failed_run_reaches_the_task_result(script):
    """conhost --headless reports 0 for a failed child; uvw passes the exit code on (memory_guard_adr.md, 0.7.1)."""
    text = script.read_text(encoding="utf-8")
    assert "-Execute $Uvw " in text
    assert "conhost.exe" not in text
    assert "-eq 'uvw.exe'" in text, "PowerShell binds an old -Uv argument to -Uvw"
