"""Parsing, assessment, publication and failure paths through the public ports, on real smartctl shapes."""

import json
import subprocess
from pathlib import Path

import pytest
from prometheus_client import generate_latest

from drive_health.adapters.publishers import LocalTextfile, WslTextfile
from drive_health.adapters.smartctl_cli import SmartctlSource
from drive_health.application.collect import Collector
from drive_health.domain import smartctl
from drive_health.domain.assessment import assess
from drive_health.domain.models import DriveHealthError, IoCounters, Status
from drive_health.domain.ratings import load_ratings, rate

FIXTURES = Path(__file__).parent / "fixtures"


def document(name: str) -> dict:
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


def reading(name: str, **kwargs):
    return rate(smartctl.parse(document(name), **kwargs), load_ratings())


def test_linux_hard_disk_reports_defect_counters_and_nominal_rpm():
    drive = reading("hdd-linux")
    assert (drive.media, drive.values["nominal_rotation_rpm"]) == ("hdd", 7200)
    assert drive.values["reported_uncorrectable_errors"] == 37
    assert drive.values["offline_uncorrectable_sectors"] == 4
    assert drive.values["spin_up_time_ms"] == 2066
    assert drive.values["load_cycles"] == 89544
    verdict = assess(drive)
    assert verdict.status is Status.WATCH
    assert "37 reported uncorrectable" in verdict.issues


def test_windows_hard_disk_takes_rpm_from_the_rating_and_flags_load_cycles():
    drive = reading("hdd-windows", windows=True)
    assert (drive.media, drive.block_device) == ("hdd", "PhysicalDrive1")
    assert drive.values["nominal_rotation_rpm"] == 7200
    assert drive.values["temperature_celsius"] < 60  # the packed raw attribute is not used
    assert "spin_up_time_ms" not in drive.values  # vendor code, not milliseconds
    assert any(issue.startswith("load cycles 2.1x") for issue in assess(drive).issues)


def test_sata_ssd_wear_comes_from_device_statistics():
    drive = reading("ssd-linux")
    assert drive.media == "ssd"
    assert drive.values["endurance_used_percent"] == 100
    assert drive.self_test is not None and drive.self_test.passed
    assert "100% endurance used" in assess(drive).issues


def test_nvme_health_log_and_namespace_name():
    drive = reading("nvme", nvme_namespaces={"nvme0": "nvme0n1"})
    assert (drive.media, drive.block_device) == ("nvme", "nvme0n1")
    assert drive.values["media_errors"] == 0
    assert drive.values["endurance_used_percent"] == 30
    assert drive.values["written_bytes"] > 3e14
    assert assess(drive).status is Status.OK


def test_failed_self_assessment_and_failed_self_test_are_failures():
    raw = document("hdd-linux")
    raw["smart_status"] = {"passed": False}
    raw["ata_smart_self_test_log"] = {"extended": {"table": [{"status": {"passed": False}, "lifetime_hours": 5}]}}
    verdict = assess(smartctl.parse(raw))
    assert verdict.status is Status.FAIL
    assert {"SMART self-assessment FAILED", "self-test failed"} <= set(verdict.issues)


def test_missing_values_stay_absent_and_missing_identity_is_an_error():
    raw = document("nvme")
    del raw["smart_status"]
    drive = smartctl.parse(raw)
    assert "smart_passed" not in drive.values
    assert "SMART status unavailable" in assess(drive).issues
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
    return Collector(FakeSource(documents), load_ratings(), lambda: 1000.0, False, {}, **kwargs)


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

    io = SimpleNamespace(
        read_count=1000, write_count=0, read_time=17, write_time=0, read_bytes=1, write_bytes=0
    )
    fake = SimpleNamespace(disk_io_counters=lambda perdisk: {"PhysicalDrive1": io})
    monkeypatch.setitem(sys.modules, "psutil", fake)

    (counters,) = platform.windows_io_counters()

    assert counters.read_seconds == 17.0
