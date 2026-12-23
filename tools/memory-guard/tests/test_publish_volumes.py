"""Volume free-space textfile through its ports: flag, never-start-WSL, exact text, roles, unreadable volumes, CLI."""

from __future__ import annotations

import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from memory_guard import cli
from memory_guard.adapters.volume_probe import PsutilVolumeProbe, caller_disk_usage
from memory_guard.application.publish_volumes import PublishVolumes
from memory_guard.config import Settings
from memory_guard.domain.errors import ProbeError, PublishError
from memory_guard.domain.models import GIB
from memory_guard.domain.volumes import (
    UnreadableVolume,
    VolumeReading,
    VolumeScan,
    VolumesStatus,
    parse_roles,
    render_volumes_textfile,
)

T0 = datetime(2026, 12, 2, 23, 0, 0, 500000, tzinfo=UTC)
SCAN = VolumeScan(
    (VolumeReading("E:", 2 * GIB, 156 * GIB), VolumeReading("D:", GIB, 742 * GIB)),
    (UnreadableVolume("X:", "PermissionError: denied"),),
)


class FakeProbe:
    def __init__(self, scan: VolumeScan = SCAN, error: Exception | None = None) -> None:
        self.value, self.error, self.calls = scan, error, 0

    def scan(self) -> VolumeScan:
        self.calls += 1
        if self.error:
            raise self.error
        return self.value


class FakeDistro:
    def __init__(self, running: bool) -> None:
        self.running, self.calls = running, 0

    def is_running(self) -> bool:
        self.calls += 1
        return self.running


class FakeWriter:
    def __init__(self, fail: bool = False) -> None:
        self.written: list[str] = []
        self.fail = fail

    def write(self, content: str) -> None:
        if self.fail:
            raise PublishError("textfile write exited 1: No such file or directory")
        self.written.append(content)


class Clock:
    def now(self) -> datetime:
        return T0


def make(enabled=True, running=True, probe: FakeProbe | None = None, writer: FakeWriter | None = None):
    probe, distro, writer = probe or FakeProbe(), FakeDistro(running), writer or FakeWriter()
    use_case = PublishVolumes(enabled, probe, distro, writer, Clock(), "host-a", {"D:": "full-ok"}, "work")
    return use_case, probe, distro, writer


EXPECTED = (
    "# HELP memory_guard_volume_free_bytes Free bytes of a fixed Windows volume available to the memory-guard user.\n"
    "# TYPE memory_guard_volume_free_bytes gauge\n"
    'memory_guard_volume_free_bytes{host="host-a",volume="D:",role="full-ok"} 1073741824\n'
    'memory_guard_volume_free_bytes{host="host-a",volume="E:",role="work"} 2147483648\n'
    "# HELP memory_guard_volume_size_bytes Total bytes of a fixed Windows volume.\n"
    "# TYPE memory_guard_volume_size_bytes gauge\n"
    'memory_guard_volume_size_bytes{host="host-a",volume="D:",role="full-ok"} 796716433408\n'
    'memory_guard_volume_size_bytes{host="host-a",volume="E:",role="work"} 167503724544\n'
    "# HELP memory_guard_volume_readable 1 when the volume's free space was read, 0 when the read failed.\n"
    "# TYPE memory_guard_volume_readable gauge\n"
    'memory_guard_volume_readable{host="host-a",volume="D:",role="full-ok"} 1\n'
    'memory_guard_volume_readable{host="host-a",volume="E:",role="work"} 1\n'
    'memory_guard_volume_readable{host="host-a",volume="X:",role="work"} 0\n'
    "# HELP memory_guard_volume_configured_missing 1 for a volume that has a configured role but was not found among "
    "the fixed volumes.\n"
    "# TYPE memory_guard_volume_configured_missing gauge\n"
    "# HELP memory_guard_volume_sample_timestamp_seconds Unix time when memory-guard sampled the volumes.\n"
    "# TYPE memory_guard_volume_sample_timestamp_seconds gauge\n"
    'memory_guard_volume_sample_timestamp_seconds{host="host-a"} 1796252400.500\n'
)


def test_disabled_flag_touches_nothing() -> None:
    use_case, probe, distro, writer = make(enabled=False)
    assert use_case().status is VolumesStatus.DISABLED
    assert (probe.calls, distro.calls, writer.written) == (0, 0, [])


def test_distro_not_running_does_not_probe_or_write() -> None:
    use_case, probe, distro, writer = make(running=False)
    assert use_case().status is VolumesStatus.DISTRO_NOT_RUNNING
    assert (probe.calls, distro.calls, writer.written) == (0, 1, [])


def test_published_text_is_exact_with_roles_and_unreadable() -> None:
    use_case, _, _, writer = make()
    outcome = use_case()
    assert outcome.status is VolumesStatus.PUBLISHED and outcome.scan == SCAN
    assert writer.written == [EXPECTED]


def test_probe_and_writer_failures_propagate() -> None:
    use_case, *_ = make(probe=FakeProbe(error=ProbeError("psutil could not list disk partitions")))
    with pytest.raises(ProbeError, match="list disk partitions"):
        use_case()
    use_case, *_ = make(writer=FakeWriter(fail=True))
    with pytest.raises(PublishError, match="exited 1"):
        use_case()


@pytest.mark.parametrize(
    ("volume", "free", "size", "match"),
    [
        ("E", 1, 2, "drive letter"),
        ("e:", 1, 2, "drive letter"),
        ("E:", -1, 2, "negative"),
        ("E:", 3, 2, "inconsistent"),
        ("E:", 0, 0, "inconsistent"),
        ("E:", 1.5, 2, "integer"),
        ("E:", True, 2, "integer"),
    ],
)
def test_malformed_readings_are_explicit(volume: str, free: object, size: object, match: str) -> None:
    with pytest.raises(ProbeError, match=match):
        VolumeReading(volume, free, size)  # type: ignore[arg-type]


def test_empty_or_duplicate_scan_is_explicit() -> None:
    with pytest.raises(ProbeError, match="no fixed volume"):
        VolumeScan((), ())
    with pytest.raises(ProbeError, match="twice"):
        VolumeScan((VolumeReading("E:", 1, 2),), (UnreadableVolume("E:", "x"),))


def test_labels_reject_injection() -> None:
    with pytest.raises(ValueError, match="host label"):
        render_volumes_textfile(SCAN, {}, "work", 'x"}\nevil 1', T0.timestamp())
    with pytest.raises(ValueError, match="default role"):
        render_volumes_textfile(SCAN, {}, 'Work"', "host-a", T0.timestamp())
    with pytest.raises(ProbeError, match="timestamp"):
        render_volumes_textfile(SCAN, {}, "work", "host-a", float("nan"))


def test_unlisted_and_missing_volumes_are_explicit() -> None:
    scan = VolumeScan((VolumeReading("E:", 1, 2),), ())
    text = render_volumes_textfile(scan, {"E:": "work", "K:": "work"}, "unassigned", "host-a", T0.timestamp())
    missing = [ln for ln in text.splitlines() if ln.startswith("memory_guard_volume_configured_missing{")]
    assert missing == ['memory_guard_volume_configured_missing{host="host-a",volume="K:",role="work"} 1']
    text = render_volumes_textfile(scan, {}, "unassigned", "host-a", T0.timestamp())
    assert 'memory_guard_volume_free_bytes{host="host-a",volume="E:",role="unassigned"} 1\n' in text


def test_parse_roles() -> None:
    assert parse_roles("e:=work| D:=full-ok |") == {"E:": "work", "D:": "full-ok"}
    assert parse_roles("") == {}
    for bad in ("E=work", "E:work", "E:=Work", "E:=", "E:=a|E:=b"):
        with pytest.raises(ValueError):
            parse_roles(bad)


def test_settings_parse_roles_from_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _env(monkeypatch, tmp_path, "true")
    monkeypatch.setenv("MEMORY_GUARD_VOLUME_ROLES", "E:=work|D:=full-ok")
    settings = Settings()  # type: ignore[call-arg]
    assert settings.volume_roles == {"E:": "work", "D:": "full-ok"}
    assert settings.volumes_publish_enabled is True and settings.volume_default_role == "unassigned"


def test_probe_keeps_fixed_volumes_and_lists_unreadable() -> None:
    parts = [
        SimpleNamespace(mountpoint="C:\\", opts="rw,fixed"),
        SimpleNamespace(mountpoint="E:\\", opts="rw,fixed"),
        SimpleNamespace(mountpoint="Z:\\", opts="rw,remote"),
        SimpleNamespace(mountpoint="R:\\", opts="cdrom"),
    ]

    def usage(mount: str):
        if mount == "E:\\":
            raise PermissionError("denied")
        return SimpleNamespace(free=5, total=10)

    scan = PsutilVolumeProbe(lambda: parts, usage).scan()
    assert scan.readings == (VolumeReading("C:", 5, 10),)
    assert [u.volume for u in scan.unreadable] == ["E:"] and "PermissionError" in scan.unreadable[0].reason


def test_probe_inconsistent_volume_is_unreadable_not_fatal() -> None:
    parts = [SimpleNamespace(mountpoint="C:\\", opts="rw,fixed"), SimpleNamespace(mountpoint="Q:\\", opts="rw,fixed")]

    def usage(mount: str):
        # A quota-limited total below the free value is inconsistent: Q: is reported, C: still published.
        return SimpleNamespace(free=100, total=10) if mount == "Q:\\" else SimpleNamespace(free=5, total=10)

    scan = PsutilVolumeProbe(lambda: parts, usage).scan()
    assert scan.readings == (VolumeReading("C:", 5, 10),)
    assert [u.volume for u in scan.unreadable] == ["Q:"] and "inconsistent" in scan.unreadable[0].reason


@pytest.mark.skipif(sys.platform != "win32", reason="GetDiskFreeSpaceExW is Windows only")
def test_caller_disk_usage_reads_a_real_volume() -> None:
    u = caller_disk_usage(os.environ.get("SystemDrive", "C:") + "\\")
    assert 0 <= u.free <= u.total and u.total > 0


def test_probe_listing_failure_is_explicit() -> None:
    def boom() -> list:
        raise OSError("device not ready")

    with pytest.raises(ProbeError, match="could not list disk partitions"):
        PsutilVolumeProbe(boom, lambda m: None).scan()


def _env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, volumes: str) -> None:
    monkeypatch.setenv("MEMORY_GUARD_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("MEMORY_GUARD_ALERT_COMMAND", "echo|{message}")
    monkeypatch.setenv("MEMORY_GUARD_HEADROOM_PUBLISH_ENABLED", "false")
    monkeypatch.setenv("MEMORY_GUARD_VOLUMES_PUBLISH_ENABLED", volumes)


def test_cli_volumes_disabled_by_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch, tmp_path, "false")
    result = CliRunner().invoke(cli.app, ["publish-headroom"])
    assert result.exit_code == 0
    assert json.loads(result.stdout)["volumes"]["status"] == "disabled"


def test_cli_volumes_published(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch, tmp_path, "true")
    use_case, *_ = make()
    monkeypatch.setattr(cli, "build_publish_volumes", lambda settings: use_case)
    result = CliRunner().invoke(cli.app, ["publish-headroom"])
    assert result.exit_code == 0
    row = json.loads(result.stdout)
    assert row["status"] == "disabled"
    assert row["volumes"]["free_bytes"] == {"E:": 2 * GIB, "D:": GIB}
    assert row["volumes"]["unreadable"] == {"X:": "PermissionError: denied"}


def test_cli_volume_failure_exits_1_but_reports_headroom(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch, tmp_path, "true")
    use_case, *_ = make(writer=FakeWriter(fail=True))
    monkeypatch.setattr(cli, "build_publish_volumes", lambda settings: use_case)
    result = CliRunner().invoke(cli.app, ["publish-headroom"])
    assert result.exit_code == 1
    assert "publish volumes failed: PublishError" in result.stderr
    row = json.loads(result.stdout)
    assert row["status"] == "disabled" and row["volumes"]["status"] == "failed"
