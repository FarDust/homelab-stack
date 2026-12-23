import pytest

from manager_admission_guard.adapters.ledger import JsonlLedger, LedgerError


def test_unwritable_ledger_raises_ledger_error(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    with pytest.raises(LedgerError):
        JsonlLedger(blocker / "decisions.jsonl").record({"a": 1})


def test_record_appends_one_line(tmp_path, capsys):
    path = tmp_path / "d" / "decisions.jsonl"
    JsonlLedger(path).record({"verdict": "admit"})
    assert path.read_text() == '{"verdict": "admit"}\n'
    assert capsys.readouterr().out == '{"verdict": "admit"}\n'
