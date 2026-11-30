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
