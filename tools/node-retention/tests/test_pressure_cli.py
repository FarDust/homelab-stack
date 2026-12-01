import json

from typer.testing import CliRunner

from node_retention import pressure_cli
from node_retention.adapters.pressure_window import FinalPressure
from node_retention.domain.pressure_window import PressureWindow


def observation(out=0, when=9.5):
    return FinalPressure(when, PressureWindow(0, out, {"dm-0": 0.0}, 5.0), 0, 0, 0, 5000, 0, 7000, 2000)


def policy():
    return json.dumps(dict(memory_psi=10, cpu_psi=40, io_full_psi=20, swapout_pages=1280,
        swapin_pages=1280, swap_free_cold_kb=3000, min_headroom_kb=3000,
        cold_headroom_kb=3000, job_kb=1000, shm_reserve_kb=1000,
        shm_budget_kb=9000, shm_min_free_kb=1000, await_limits_ms={"dm-0": 40}))


def test_cli_never_calls_observation_a_grant(monkeypatch):
    monkeypatch.setattr(pressure_cli, "sample_pressure", lambda _: observation())
    runner = CliRunner()
    result = runner.invoke(pressure_cli.app, ["--device", "dm-0"])
    assert result.exit_code == 0
    assert json.loads(result.stdout)["assessment"] == "observation-only"
    monkeypatch.setattr(pressure_cli, "monotonic", lambda: 10)
    result = runner.invoke(pressure_cli.app, ["--device", "dm-0", "--policy-json", policy()])
    assert result.exit_code == 0
    assert json.loads(result.stdout)["assessment"] == "pressure-pass-only"


def test_cli_refuses_pressure_and_invalid_or_stale_policy(monkeypatch):
    runner = CliRunner()
    monkeypatch.setattr(pressure_cli, "sample_pressure", lambda _: observation(out=1280))
    monkeypatch.setattr(pressure_cli, "monotonic", lambda: 10)
    result = runner.invoke(pressure_cli.app, ["--device", "dm-0", "--policy-json", policy()])
    assert result.exit_code == 75
    assert json.loads(result.stdout)["assessment"] == "refused"
    result = runner.invoke(pressure_cli.app, ["--device", "dm-0", "--policy-json", "{}"])
    assert result.exit_code == 2
    monkeypatch.setattr(pressure_cli, "sample_pressure", lambda _: observation(when=8.0))
    result = runner.invoke(pressure_cli.app, ["--device", "dm-0", "--policy-json", policy()])
    assert result.exit_code == 2


def test_future_observation_is_unknown(monkeypatch):
    monkeypatch.setattr(pressure_cli, "sample_pressure", lambda _: observation(when=11.0))
    monkeypatch.setattr(pressure_cli, "monotonic", lambda: 10.0)
    result = CliRunner().invoke(pressure_cli.app, ["--device", "dm-0", "--policy-json", policy()])
    assert result.exit_code == 2
