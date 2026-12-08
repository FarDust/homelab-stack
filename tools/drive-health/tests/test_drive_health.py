"""Parsing, assessment, publication and failure paths through the public ports, on real smartctl shapes."""

import json
import subprocess
import sys
from pathlib import Path

import pytest
from prometheus_client import generate_latest

from drive_health.adapters.publishers import LocalTextfile, WslTextfile
from drive_health.adapters.smartctl_cli import SmartctlSource
from drive_health.application.collect import Collector
from drive_health.domain import smartctl
from drive_health.domain.models import DriveHealthError, IoCounters, Level
from drive_health.domain.verdict import judge
from drive_health.domain.wording import STATE

FIXTURES = Path(__file__).parent / "fixtures"


def document(name: str) -> dict:
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


def reading(name: str, **kwargs):
    return smartctl.parse(document(name), **kwargs)


def test_linux_hard_disk_reports_defect_counters_and_nominal_rpm():
    drive = reading("hdd-linux")
    assert (drive.media, drive.values["nominal_rotation_rpm"]) == ("hdd", 7200)
    assert drive.values["reported_uncorrectable_errors"] == 37
    assert drive.values["offline_uncorrectable_sectors"] == 4
    assert drive.values["spin_up_time_ms"] == 2066
    assert drive.values["load_cycles"] == 89544
    verdict = judge(drive)
    assert STATE[verdict.level] == "Replace now"
    assert verdict.reason == "4 unreadable sectors found by the disk's own scan; normal is 0 (and 1 more warning)"
    assert "37 reads the disk could not recover; normal is 0" in [f.text for f in verdict.findings]
    assert verdict.action.startswith("Copy what matters to another disk today")


def test_windows_hard_disk_is_recognised_without_its_rotation_rate():
    drive = reading("hdd-windows", windows=True)
    assert (drive.media, drive.block_device) == ("hdd", "PhysicalDrive1")
    assert "nominal_rotation_rpm" not in drive.values  # Windows hides it; no hand-filled table supplies it
    assert drive.values["temperature_celsius"] < 60  # the packed raw attribute is not used
    assert "spin_up_time_ms" not in drive.values  # vendor code, not milliseconds
    assert (
        drive.values["load_cycles"] > 600_000
    )  # published as a value; the drive reports no rated limit to judge it by
    assert judge(drive).level is Level.OK


def test_sata_ssd_wear_comes_from_device_statistics():
    drive = reading("ssd-linux")
    assert drive.media == "ssd"
    assert drive.values["endurance_used_percent"] == 100
    assert drive.self_test is not None and drive.self_test.passed
    verdict = judge(drive)
    assert (STATE[verdict.level], verdict.reason) == (
        "Replace soon",
        "Has written all the data its maker guarantees (100 % of its rated life); normal is under 100 %",
    )
    assert verdict.action.startswith("Still working; keep it on.")


def test_nvme_health_log_and_namespace_name():
    drive = reading("nvme", nvme_namespaces={"nvme0": "nvme0n1"})
    assert (drive.media, drive.block_device) == ("nvme", "nvme0n1")
    assert drive.values["media_errors"] == 0
    assert drive.values["endurance_used_percent"] == 30
    assert drive.values["written_bytes"] > 3e14
    verdict = judge(drive)
    assert (verdict.level, verdict.action) == (Level.OK, "Nothing to do.")
    assert verdict.reason == "0 bad sectors or read errors; 30 % of its rated life used"


def test_failed_self_assessment_and_failed_self_test_are_failures():
    raw = document("hdd-linux")
    raw["smart_status"] = {"passed": False}
    raw["ata_smart_self_test_log"] = {"extended": {"table": [{"status": {"passed": False}, "lifetime_hours": 5}]}}
    verdict = judge(smartctl.parse(raw))
    assert verdict.level is Level.REPLACE_NOW
    texts = [f.text for f in verdict.findings]
    assert texts[:2] == [
        "The disk reports itself as failing (SMART); normal is that it reports passed",
        "The disk failed its own last self-test; normal is that it passes",
    ]


def test_missing_values_stay_absent_and_missing_identity_is_an_error():
    raw = document("nvme")
    del raw["smart_status"]
    drive = smartctl.parse(raw)
    assert "smart_passed" not in drive.values
    verdict = judge(drive)
    assert STATE[verdict.level] == "No data"
    assert verdict.reason == "The disk does not report its SMART health; normal is that it does"
    del raw["serial_number"]
    with pytest.raises(DriveHealthError, match="serial_number"):
        smartctl.parse(raw)


class FakeSource:
    def __init__(self, documents):
        self.documents = documents

    def scan(self):
        return [(device, "x") for device in self.documents]

    def read(self, device, device_type):
        result = self.documents[device]
        if isinstance(result, Exception):
            raise result
        return result


def collector(documents, **kwargs):
    return Collector(FakeSource(documents), lambda: 1000.0, False, {}, **kwargs)


def test_one_unreadable_drive_is_reported_and_the_rest_is_published(tmp_path):
    source = {"/dev/sda": document("ssd-linux"), "/dev/sdb": DriveHealthError("open failed"), "/dev/sdc": None}
    target = tmp_path / "drive_health.prom"
    result = collector(source).publish("node-a", LocalTextfile(target))
    assert len(result.drives) == 1
    assert [f.device for f in result.failures] == ["sdb"]
    assert result.asleep == ["sdc"]
    text = target.read_text()
    assert 'drive_health_collect_success{device="sdb",host="node-a"} 0.0' in text
    assert 'drive_health_last_run_timestamp_seconds{host="node-a"} 1000.0' in text
    assert "drive_health_status{" in text
    assert 'state="Replace soon"' in text and "drive_health_location_success" not in text


def test_excluded_devices_are_never_read():
    source = {"/dev/sda": document("ssd-linux"), "/dev/sdc": RuntimeError("must not be read")}
    assert collector(source, exclude=frozenset({"sdc"})).collect().failures == []


def test_an_empty_scan_is_an_error_not_a_healthy_publication():
    with pytest.raises(DriveHealthError):
        collector({}).collect()


def test_io_counters_join_by_block_device():
    from drive_health.domain import metrics

    drive = reading("hdd-windows", windows=True)
    counters = [IoCounters("PhysicalDrive1", 10, 5, 0.5, 0.25, 100, 50)]
    text = generate_latest(metrics.render("pc", [drive], [], 1.0, counters)).decode()
    assert "drive_health_io_read_seconds_total{" in text


def completed(code, payload):
    return lambda *a, **k: subprocess.CompletedProcess(a, code, json.dumps(payload).encode(), b"")


def test_smartctl_exit_bits():
    assert SmartctlSource("smartctl", 1, completed(64, {"ok": 1})).read("/dev/sda", "sat") == {"ok": 1}
    standby = {"smartctl": {"messages": [{"string": "Device is in STANDBY mode, exit(2)"}]}}
    assert SmartctlSource("smartctl", 1, completed(2, standby)).read("/dev/sda", "sat") is None
    with pytest.raises(DriveHealthError):
        SmartctlSource("smartctl", 1, completed(2, {})).read("/dev/sda", "sat")


def test_a_stopped_wsl_distro_is_skipped_not_started():
    calls = []

    def runner(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, "Other\r\n".encode("utf-16-le"), b"")

    publisher = WslTextfile("Ubuntu", "/x.prom", 1, runner)
    publisher.publish(__import__("prometheus_client").CollectorRegistry())
    assert publisher.skipped and len(calls) == 1


def test_linux_sata_scan_type_is_left_to_autodetection():
    calls = []

    def runner(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, b"{}", b"")

    source = SmartctlSource("smartctl", 1, runner)
    source.read("/dev/sda", "scsi")
    source.read("/dev/nvme0", "nvme")
    assert "--device" not in calls[0]
    assert calls[1][-3:] == ["--device", "nvme", "/dev/nvme0"]


def test_a_drive_without_a_smart_verdict_counts_as_unreadable():
    from drive_health.domain import metrics

    raw = document("hdd-linux")
    del raw["smart_status"]
    text = generate_latest(metrics.render("n", [smartctl.parse(raw)], [], 1.0)).decode()
    assert 'drive_health_collect_success{device="sdc",host="n"} 0.0' in text


def test_windows_io_times_are_seconds(monkeypatch):
    import sys
    from types import SimpleNamespace

    from drive_health.adapters import platform

    io = SimpleNamespace(read_count=1000, write_count=0, read_time=17, write_time=0, read_bytes=1, write_bytes=0)
    fake = SimpleNamespace(disk_io_counters=lambda perdisk: {"PhysicalDrive1": io})
    monkeypatch.setitem(sys.modules, "psutil", fake)

    (counters,) = platform.windows_io_counters()

    assert counters.read_seconds == 17.0


def test_identity_reads_like_the_label_on_the_drive():
    from dataclasses import replace

    from drive_health.domain import wording

    drive = replace(reading("hdd-linux"), locations=("/", "/srv", "/var/lib/data", "/mnt/x"))
    assert wording.identity("node-a", drive) == "node-a · / /srv /var/lib/data +1 · WDC WD10EZEX · 1 TB · HDD"
    assert wording.size(120034123776) == "120 GB"
    assert wording.size(None) == "no data"
    assert wording.location(None) == "no data"
    assert wording.location(()) == "not mounted"
    assert wording.number(2744) == "2,744"


@pytest.mark.parametrize(
    ("media", "values", "state", "reason"),
    [
        ("hdd", {"smart_passed": 1, "pending_sectors": 2}, "Replace now", "2 sectors that cannot be read"),
        ("ssd", {"smart_passed": 1, "pending_sectors": 2}, "Replace soon", "2 sectors that cannot be read"),
        ("nvme", {"smart_passed": 1, "media_errors": 2744}, "Replace soon", "2,744 data errors"),
        (
            "nvme",
            {"smart_passed": 1, "critical_warning": 8},
            "Replace now",
            "The disk raised a critical alarm: it switched",
        ),
        ("ssd", {"smart_passed": 1, "endurance_used_percent": 95}, "Keep an eye on it", "Has written 95 %"),
        ("ssd", {"smart_passed": 1, "reallocated_sectors": 2}, "Keep an eye on it", "2 bad sectors already swapped"),
        ("hdd", {"smart_passed": 1, "crc_errors": 3}, "Keep an eye on it", "3 transfer errors on the cable"),
        ("hdd", {"smart_passed": 1, "temperature_celsius": 55}, "Keep an eye on it", "Temperature above 50 °C"),
        ("ssd", {"smart_passed": 1, "temperature_celsius": 55}, "Healthy", "The disk reports no errors"),
        ("hdd", {"smart_passed": 1}, "Healthy", "The disk reports no errors"),
        (
            "nvme",
            {"smart_passed": 1, "critical_warning": 2},
            "Keep an eye on it",
            "The disk raised its own temperature",
        ),
        ("nvme", {"smart_passed": 1, "critical_warning": 1}, "Replace now", "The disk raised a critical alarm: spare"),
        (
            "nvme",
            {"smart_passed": 1, "critical_warning": 4},
            "Replace now",
            "The disk raised a critical alarm: internal",
        ),
        (
            "nvme",
            {"smart_passed": 1, "critical_warning": 0x10},
            "Replace now",
            "The disk raised a critical alarm: its backup",
        ),
        (
            "nvme",
            {"smart_passed": 1, "critical_warning": 0x20},
            "Replace now",
            "The disk raised a critical alarm: an undocumented",
        ),
        ("ssd", {"smart_passed": 1, "endurance_used_percent": 89}, "Healthy", "89 % of its rated life used"),
        ("ssd", {"smart_passed": 1, "endurance_used_percent": 100}, "Replace soon", "Has written all the data"),
        ("nvme", {"smart_passed": 1, "temperature_celsius": 71}, "Keep an eye on it", "Temperature above 70 °C"),
    ],
)
def test_thresholds_give_one_plain_state(media, values, state, reason):
    from drive_health.domain.models import Drive

    verdict = judge(Drive("sda", "sda", "M", "S", "F", media, dict(values)))
    assert STATE[verdict.level] == state
    assert verdict.reason.startswith(reason)
    assert verdict.action  # every state answers what to do


def test_published_verdict_carries_every_display_label_and_the_defect_sum():
    from dataclasses import replace

    from drive_health.domain import metrics

    drive = replace(reading("hdd-linux"), locations=("/srv",))
    text = generate_latest(metrics.render("node-a", [drive], [], 1.0, located=True)).decode()
    verdict = next(line for line in text.splitlines() if line.startswith("drive_health_verdict{"))
    for label in (
        'state="Replace now"',
        'kind="HDD"',
        'size="1 TB"',
        'location="/srv"',
        'disk="node-a · /srv · WDC WD10EZEX · 1 TB · HDD"',
        'action="Copy what matters',
    ):
        assert label in verdict
    assert verdict.endswith(" 3.0")
    assert "drive_health_status{" in text and "drive_health_issue" not in text
    assert any(line.startswith("drive_health_defects{") and line.endswith(" 41.0") for line in text.splitlines())
    assert 'drive_health_location_success{host="node-a"} 1.0' in text
    assert text.count("drive_health_finding{") == 2


def test_a_failed_location_lookup_keeps_health_and_says_no_data(tmp_path):
    def broken():
        raise DriveHealthError("WMI unavailable")

    target = tmp_path / "drive_health.prom"
    result = collector({"/dev/sda": document("ssd-linux")}, locate=broken).publish("n", LocalTextfile(target))
    assert result.location_error == "locations: WMI unavailable"
    text = target.read_text(encoding="utf-8")
    assert 'location="no data"' in text and 'drive_health_location_success{host="n"} 0.0' in text


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX device paths and symlinks")
def test_linux_mounts_resolve_partitions_and_lvm_to_the_whole_disk(tmp_path):
    from drive_health.adapters.locations import linux_locations

    block = tmp_path / "block"
    for disk, parts in (("sda", ["sda1", "sda2"]), ("sdc", ["sdc1"]), ("nvme0n1", ["nvme0n1p1"])):
        for part in parts:
            (block / "devices" / disk / part).mkdir(parents=True)
            (block / "devices" / disk / part / "partition").write_text("1")
            (block / part).symlink_to(block / "devices" / disk / part, target_is_directory=True)
    (block / "dm-0" / "slaves" / "sdc1").mkdir(parents=True)
    dev = tmp_path / "dev"
    dev.mkdir()
    for name in ("sda1", "sda2", "dm-0", "nvme0n1p1"):
        (dev / name).write_text("")
    mounts = tmp_path / "mounts"
    mounts.write_text(
        f"{dev}/sda2 / ext4 rw 0 0\n{dev}/sda1 /boot/efi vfat rw 0 0\n{dev}/dm-0 /srv/my\\040data ext4 rw 0 0\n"
        f"{dev}/dm-0 /var/lib/docker/volumes/x ext4 rw 0 0\n{dev}/nvme0n1p1 /home ext4 rw 0 0\n"
        "overlay /x overlay rw 0 0\n",
        encoding="utf-8",
    )
    (block / "sdc").mkdir()
    (block / "sdc" / "size").write_text("1953525168\n")
    got = linux_locations(mounts, block, f"{dev}/")
    assert {disk: p.locations for disk, p in got.items() if p.locations} == {
        "sda": ("/",),
        "sdc": ("/srv/my data",),
        "nvme0n1": ("/home",),
    }
    assert got["sdc"].size_bytes == 1000204886016


def test_windows_letters_come_before_folders_and_unlettered_labels():
    from drive_health.adapters.locations import Volume, windows_layout

    got = windows_layout(
        [
            Volume((0,), "L:", (), "WSL-DATA", 10**11),
            Volume((0,), "C:", (), None, 10**11),
            Volume((0,), None, ("C:\\Cache",), "Cache", 10**11),
            Volume((0,), None, (), None, 5 * 10**8),
            Volume((3,), None, (), "datos", 10**11),
            Volume((3,), None, (), "Recovery", 10**8),
        ],
        {0: 512 * 10**9, 3: 512 * 10**9, 5: 10**12},
    )
    assert {disk: p.locations for disk, p in got.items()} == {
        "PhysicalDrive0": ("C:", "L:", "C:\\Cache"),
        "PhysicalDrive3": ("datos (no letter)",),
        "PhysicalDrive5": (),
    }
    assert got["PhysicalDrive0"].size_bytes == 512 * 10**9


def test_the_platform_size_fills_a_capacity_smartctl_hid():
    from drive_health.domain.models import Placement

    raw = document("hdd-windows")
    del raw["user_capacity"]
    source = {"/dev/sdb": raw}
    found = Collector(
        FakeSource(source),
        lambda: 1.0,
        True,
        {},
        locate=lambda: {"PhysicalDrive1": Placement(("D:", "E:"), 1000204886016)},
    ).collect()
    (drive,) = found.drives
    assert (drive.locations, drive.capacity_bytes) == (("D:", "E:"), 1000204886016)


def test_volume_disk_extents_are_parsed_with_their_padding():
    import struct as st

    from drive_health.adapters.locations import disk_numbers

    raw = st.pack("<I4x", 2) + st.pack("<I4xqq", 3, 1024, 2**40) + st.pack("<I4xqq", 5, 0, 2**30)
    assert disk_numbers(raw) == (3, 5)
    with pytest.raises(DriveHealthError, match="spans 9 extents"):
        disk_numbers(st.pack("<I4x", 9) + bytes(24))


def test_mount_escapes_and_hidden_paths_match_whole_components():
    from drive_health.adapters.locations import _hidden, _unescape

    assert _unescape("/mnt/música\040x") == "/mnt/música x"
    assert _hidden("/boot/efi") and _hidden("/var/lib/docker/volumes/x")
    assert not _hidden("/bootstrap") and not _hidden("/running") and not _hidden("/")


def test_every_level_publishes_its_wording_for_the_consumers():
    from drive_health.domain import metrics

    text = generate_latest(metrics.render("node-a", [], [], 1.0)).decode()
    rows = [line for line in text.splitlines() if line.startswith("drive_health_text_info{")]
    for key in ('key="level"', 'key="vanished"', 'key="stale"', 'key="unreadable"'):
        assert any(key in row for row in rows)
    for level in Level:
        assert any(f'key="level",level="{int(level)}"' in row and STATE[level] in row for row in rows)


# Presentation code holds generic rules only: nothing written for one host, drive model or serial.
_PRESENTATION = ("domain/wording.py", "domain/verdict.py", "domain/metrics.py", "cli.py", "adapters/locations.py")
_REPO = Path(__file__).resolve().parents[3]
_SPECIFIC = (
    r"\b(WDC|WD\d|KINGSTON|SKC|SUV\d|SAMSUNG|SEAGATE|ST\d{3,}|TOSHIBA|CRUCIAL|ADATA|PERFECT-|P3-\d|HGST|SANDISK)"
)


def _literals(path: Path) -> list[str]:
    import ast

    tree = ast.parse(path.read_text(encoding="utf-8"))
    return [node.value for node in ast.walk(tree) if isinstance(node, ast.Constant) and isinstance(node.value, str)]


def _hosts() -> set[str]:
    """Hosts to guard against: this machine plus DRIVE_HEALTH_GUARD_HOSTS (comma separated); none is listed here."""
    import os
    import socket

    extra = {h.strip() for h in os.environ.get("DRIVE_HEALTH_GUARD_HOSTS", "").split(",") if h.strip()}
    if os.environ.get("CI") and not extra:
        raise AssertionError("set DRIVE_HEALTH_GUARD_HOSTS in CI, or the host guard checks only the runner")
    return {socket.gethostname().split(".")[0].lower(), *extra}


def test_presentation_code_names_no_host_model_or_serial():
    import re

    package = Path(__file__).resolve().parents[1] / "src" / "drive_health"
    hosts = _hosts()
    for relative in _PRESENTATION:
        for literal in _literals(package / relative):
            assert not re.search(_SPECIFIC, literal, re.IGNORECASE), f"{relative}: drive model literal {literal!r}"
            serial = r"\b(?=[A-Z0-9-]*[A-Z])[A-Z0-9]{2,}-?[A-Z0-9]*\d{5,}\b"  # letters and a long digit run
            assert not re.search(serial, literal), f"{relative}: serial-like {literal!r}"
            named = [host for host in hosts if re.search(rf"\b{re.escape(host)}\b", literal)]
            assert not named, f"{relative}: host literal {literal!r}"


def test_dashboard_and_alerts_hold_no_rule_prose_or_device_literals():
    import re

    dashboard = (_REPO / "stacks/main/configs/grafana/provisioning/dashboards/custom/drive_health.json").read_text(
        encoding="utf-8"
    )
    alerts = (_REPO / "stacks/main/configs/grafana/provisioning/alerting/behavioral_rules.yml").read_text(
        encoding="utf-8"
    )
    group = alerts[alerts.index("name: Drive health") :]
    for name, text in (("dashboard", dashboard), ("alerts", group)):
        assert not re.search(_SPECIFIC, text), f"{name}: drive model literal"
        for host in _hosts():
            assert not re.search(rf"\b{re.escape(host)}\b", text), f"{name}: host literal {host}"
        # the producer's sentences reach these files only through labels
        for level in Level:
            assert wording_action(level) not in text, f"{name}: copied action text for {STATE[level]}"
            assert f'"{STATE[level]}"' not in text, f"{name}: copied state name {STATE[level]}"
        for _labels, _level in consumer_texts():
            for sentence in (_labels.get("reason"), _labels.get("action")):
                if sentence:
                    assert sentence not in text, f"{name}: copied producer sentence {sentence!r}"
        assert "rated_" not in text


def consumer_texts():
    from drive_health.domain.wording import consumer_texts as texts

    return texts()


def wording_action(level):
    from drive_health.domain.wording import ACTION

    return ACTION[level]
