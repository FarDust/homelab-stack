# Physical drive health monitoring

Date: 2026-12-08. Status: accepted.

## Context

Free space was already charted. Nothing told whether a physical drive is deteriorating. Netdata's `smartctl` collector
exports ATA attributes for some Linux nodes, but only status, temperature and hours for NVMe, no self-test results,
nothing for the Windows host under the WSL node, and no alert used any of it.

## Decision

- `tools/drive-health` reads `smartctl --json --xall --nocheck standby` and writes `drive_health_*` metrics to the
  node-exporter textfile collector every 15 minutes. systemd timer (root, idle priority, no network) on Linux nodes;
  a non-elevated Task Scheduler entry on the Windows host that publishes into the running WSL guest and never starts it.
- It computes one verdict per drive (`drive_health_status`: 0 ok, 1 watch, 2 fail) so the dashboard, the alerts and the
  host console cannot disagree. A value a drive does not expose stays absent; it is never 0.
- Latency comes from node-exporter disk counters (Windows: psutil counters published by the tool) and is compared with
  the drive's own 28 day median of hourly averages. Rated figures live in `ratings.toml`, only from manufacturer sheets.
- Dashboard `drive-health` and the `Drive health` alert group are provisioned from this repository. Alerts: failed drive
  and growing defect counters and unreadable drives (core); latency above 3x baseline for 6 h with a floor of 50 ms
  (HDD) or 15 ms (SSD), temperature, endurance at 90 % (maintenance). Free space on game disks stays out of scope.
- The tool never starts a self-test. Short and long tests are a manual operation, announced beforehand.

## Alternatives

- `smartctl_exporter` (prometheus-community): needs a privileged long-running listener, which Swarm cannot grant, and
  has no textfile output.
- `smartmon.sh`/`smartmon.py` textfile scripts (prometheus-community): no NVMe health log, self-test log or Windows.
- Netdata alone: gaps above. It stays as the long history of ATA counters.

## Consequences

- Live rotation speed is not measurable: drives report only the nominal rpm. Spin-up time, spin retries and seek error
  scores are the available mechanical indicators.
- Virtual disks (WSL guest, cloud VMs) expose no SMART data and are not covered.
- Windows hides ATA thresholds from a non-elevated read, so threshold failures there rely on the overall SMART status.
- Observed peak throughput depends on the workload; it is shown beside the rating, not alerted on.
- Dependencies: smartmontools, prometheus-client (4k+ stars, Prometheus project), pydantic-settings (Pydantic team),
  typer and rich (above 1,000 stars each), psutil (above 1,000 stars, Windows only).

## Install, verify, roll back

Linux node, from a checkout of `main`:

```sh
sudo install -d /opt/drive-health && sudo cp -r tools/drive-health/{pyproject.toml,uv.lock,src,deploy} /opt/drive-health/
cd /opt/drive-health && sudo env UV_LINK_MODE=copy UV_PYTHON_INSTALL_DIR=/opt/drive-health/.python \
  uv sync --frozen --reinstall --no-dev --python 3.13 --managed-python
sudo cp deploy/drive-health.{service,timer} /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now drive-health.timer && sudo systemctl start drive-health.service
```

`smartmontools` must be installed. Roll back: `sudo systemctl disable --now drive-health.timer`, then remove the two
unit files, `/opt/drive-health` and `drive_health.prom` in the textfile directory.

Windows host: copy `tools/drive-health` off the checkout, write a private env file with `DRIVE_HEALTH_HOST`,
`DRIVE_HEALTH_SMARTCTL` and `DRIVE_HEALTH_WSL_DISTRO`, then run `deploy/register-windows-task.ps1`.
Roll back with `Unregister-ScheduledTask`.

Grafana: bump `GRAFANA_CONFIG_VERSION` (dashboard) and deploy the `grafana` service with `cluster-utils`; roll back by
deploying the previous commit with a new version.

Verification: `uv run --project tools/drive-health pytest`, `drive-health show` on the host, then query
`drive_health_status` in Prometheus and open the dashboard.

## Amendment 2026-12-08: Windows I/O time unit

psutil 7.2.2 and earlier return `read_time` and `write_time` in seconds on Windows although they document milliseconds (upstream issue giampaolo/psutil#3002, fixed on master). 0.1.0 divided by 1000. 0.1.1 uses the value as seconds and caps psutil at 7.2.2; raising the cap requires converting from milliseconds in the same change. Verified by `test_windows_io_times_are_seconds`.
