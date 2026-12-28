from configparser import ConfigParser
from pathlib import Path


def test_guard_and_apply_are_system_units_with_read_capabilities() -> None:
    # A user unit cannot be granted the capabilities the 0.8.0 process scan needs, so the plan fails closed and the
    # root floor is never enforced (docs/adr/node_disk_retention_adr.md, "Guard and apply as system units").
    deploy = Path(__file__).resolve().parents[1] / "deploy"
    assert not (deploy / "node-retention-guard.service").exists()
    assert not (deploy / "node-retention-apply.service").exists()
    for command in ("guard", "apply"):
        parser = ConfigParser(interpolation=None, strict=False)
        parser.read(deploy / f"node-retention-{command}@.service", encoding="utf-8")
        svc = parser["Service"]
        assert svc["User"] == "%i"
        expected = [command, "--no-collect-shm"] if command == "guard" else [command]
        assert svc["ExecStart"].split()[1:] == expected
        assert "uv run" not in svc["ExecStart"]  # a built release environment, independent of the uv cache
        assert "UV_LINK_MODE=copy" in svc["Environment"].split()
        assert "import rich.console, psutil" in svc["ExecStartPre"]
        assert set(svc["AmbientCapabilities"].split()) == {"CAP_SYS_PTRACE", "CAP_DAC_READ_SEARCH"}
        assert set(svc["CapabilityBoundingSet"].split()) == {"CAP_SYS_PTRACE", "CAP_DAC_READ_SEARCH"}
        assert svc["NoNewPrivileges"] == "yes"
        timer = ConfigParser(interpolation=None, strict=False)
        timer.read(deploy / f"node-retention-{command}@.timer", encoding="utf-8")
        assert timer.has_section("Install")


def test_shm_gc_system_unit_runs_only_tmpfs_collection_with_read_capabilities() -> None:
    # A hold on the user guard/apply timers must not stop tmpfs collection, and 0.8.0 process scans need to read
    # other users' /proc entries (docs/adr/node_disk_retention_adr.md, "Tmpfs collection apart from the root hold").
    deploy = Path(__file__).resolve().parents[1] / "deploy"
    parser = ConfigParser(interpolation=None, strict=False)
    parser.read(deploy / "node-retention-shm-gc@.service", encoding="utf-8")
    svc = parser["Service"]
    assert svc["User"] == "%i"
    assert svc["ExecStart"].split()[-1] == "shm-gc"
    assert "uv run" not in svc["ExecStart"]  # a built release environment, independent of the uv cache
    assert set(svc["AmbientCapabilities"].split()) == {"CAP_SYS_PTRACE", "CAP_DAC_READ_SEARCH"}
    assert set(svc["CapabilityBoundingSet"].split()) == {"CAP_SYS_PTRACE", "CAP_DAC_READ_SEARCH"}
    assert svc["NoNewPrivileges"] == "yes"
    timer = ConfigParser(interpolation=None, strict=False)
    timer.read(deploy / "node-retention-shm-gc@.timer", encoding="utf-8")
    assert timer["Timer"]["OnUnitInactiveSec"] == "10min"
