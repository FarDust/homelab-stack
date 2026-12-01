from configparser import ConfigParser
from pathlib import Path


def test_uv_units_use_copy_and_check_runtime_imports() -> None:
    deploy = Path(__file__).resolve().parents[1] / "deploy"
    checked = []
    for service in sorted(deploy.glob("*.service")):
        parser = ConfigParser(interpolation=None, strict=False)
        parser.read(service, encoding="utf-8")
        section = parser["Service"]
        if "uv run" not in section["ExecStart"]:
            continue
        checked.append(service.name)
        assert "UV_LINK_MODE=copy" in section["Environment"].split()
        assert "import rich.console, psutil" in section["ExecStartPre"]
    assert set(checked) == {"node-retention-apply.service", "node-retention-guard.service"}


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
