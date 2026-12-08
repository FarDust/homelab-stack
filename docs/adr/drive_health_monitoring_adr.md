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

## Amendment 2026-12-08: plain-Spanish verdicts (drive-health 0.2.0)

### Context

Gabriel, after the first version of the dashboard (verbatim): "Está curioso tu panel pero igual pusiste estados que no
son tan interpretables". The 0.1 states (`OK`, `WATCH`, `FAIL`, numeric `drive_health_status`) and English issue codes
("37 reported uncorrectable") did not say how bad a drive is, why, what to do or whether it is getting worse, and the
drives were named by device ids (`sdc`, `PhysicalDrive3`).

### Decision

- drive-health computes one verdict per drive and publishes every human text itself, so Grafana, the alerts and
  cluster-console show the same words: `drive_health_verdict` (value = level) with labels `state`, `reason`, `action`,
  `kind`, `size`, `location` and `disk` (`host · location · model · size · kind`), one `drive_health_finding` per
  observation, and `drive_health_defects` (sum of defect counters) for the trend. The contract is in this section.
- States, worst first (value -1 to 3, never shown as a number): **Cambiar ya** (3), **Cambiar pronto** (2),
  **Vigilar** (1), **Bien** (0), **Sin dato** (-1). The reason is one sentence with the number and what normal is,
  for example "4 sectores ilegibles encontrados por el propio disco; lo normal es 0 (y 1 aviso más)".
- Trend comes from Prometheus history, not from tool state: new defects in 7 days
  (`clamp_min(max(drive_health_defects) - min_over_time(drive_health_defects[7d]), 0)`): "Estable", new defects in
  red (dashboard "N nuevos en 7 días", console "Empeora: +N en 7 días"), or "sin dato" when the drive exposes no
  defect counter. The "Empeora" alert looks at 24 h so it reacts the same day.
- Identity: Windows drive letters, mount folders and the label of an unlettered volume of 1 GiB or more
  (WMI `Win32_Volume` plus `IOCTL_VOLUME_GET_VOLUME_DISK_EXTENTS` through pywin32, without elevation), Linux mount
  points from `/proc/self/mounts` resolved through partitions, device-mapper and MD members in `/sys/class/block`;
  size from smartctl, else WMI `Win32_DiskDrive` or sysfs. A failed lookup publishes `location="sin dato"` and
  `drive_health_location_success 0`, never a guessed name.
- Labels hold values that change rarely: temperature findings name the limit, not the live reading; load cycles are a
  ratio with one decimal; a "Bien" reason lists only counters the drive exposes. A 15 minute run therefore does not
  create a new series, and an alert keeps its identity until the reason really changes (a growing defect count does
  change it; the state alerts wait 5 min, 10 min and 30 min so they still fire on a drive that keeps degrading).
- Stale and missing data, the same in the dashboard and cluster-console: a host whose last run is older than one hour
  keeps a bad state and turns "Bien" into "Sin dato"; a drive seen in the last 7 days that no longer reports keeps the
  worst state of its last 7 days with "el disco dejó de aparecer" (a reason change starts a new series, so the worse
  one wins), or shows "Sin dato"; a drive that answers no SMART read shows
  "Sin dato". The five tiles count the same rows as the table.
- Alerts follow the states: `drive_health_replace_now` (Cambiar ya, critical), `drive_health_replace_soon`
  (Cambiar pronto, warning), `drive_health_watch` (Vigilar, maintenance), `drive_health_errors_growing` (Empeora),
  `drive_health_unreadable` (Sin dato), plus the unchanged latency and disappeared-drive rules, all with Spanish text.
  `drive_health_failed`, `drive_health_temperature_high` and `drive_health_endurance_exhausted` are deleted through
  `deleteRules`; their conditions now live in the states.
- `drive_health_status` stays one release for old consumers (-1 and 1 and 2 map to 1, 3 maps to 2) and is removed in
  0.3.0. `drive_health_issue` is removed.

### Thresholds and sources

| State | Condition | Why |
|---|---|---|
| Cambiar ya | SMART overall status failed, an NVMe critical warning bit other than temperature (spare, reliability, read-only, volatile backup), available spare under the vendor threshold, an ATA attribute at its threshold, last self-test failed | The drive itself declares failure. NVM Express Base Specification, SMART / Health Information log (critical warning bits, available spare threshold). |
| Cambiar ya | HDD with pending (197) or offline uncorrectable (198) sectors above 0 | Data on the drive is already unreadable. Pinheiro, Weber, Barroso, "Failure Trends in a Large Disk Drive Population", FAST 2007: after the first offline reallocation a drive was 21 times and after the first probational (pending) count 16 times more likely to fail within 60 days. Backblaze, "What SMART Stats Tell Us About Hard Drives" (2016), uses SMART 5, 187, 188, 197 and 198 above 0 as failure indicators. |
| Cambiar pronto | HDD reported uncorrectable (187) above 0; SSD pending, offline uncorrectable or reported uncorrectable above 0; NVMe media and data integrity errors above 0 | Unrecoverable reads. SSDs remap blocks routinely and an uncorrectable error is common but predictive (Schroeder, Lagisetty, Merchant, "Flash Reliability in Production: The Expected and the Unexpected", FAST 2016), so it is one step below a spinning disk. |
| Cambiar pronto | Endurance used 100 % or more | JEDEC JESD218: the rated endurance is the write volume up to which the vendor guarantees retention; past it the drive may keep working without that guarantee. NVMe "Percentage Used" may exceed 100. |
| Vigilar | Endurance used 90 % to 99 % | Time to buy the replacement before the rating is consumed. |
| Vigilar | Reallocated sectors (5) or spin retries (10) above 0 | Defects already handled by the drive; the trend says whether they grow (Pinheiro et al. 2007: reallocations raise the 60 day failure rate 14 times, so a growing count raises the "Empeora" alert). |
| Vigilar | Interface CRC errors (199) above 0 | Usually the cable or port, not the media. |
| Vigilar | Load/unload cycles above the manufacturer rating | Rating from the sheet in `ratings.toml`; a parking-heavy power policy, not a defect by itself. |
| Vigilar | Temperature above 50 °C (HDD) or 70 °C (SSD, NVMe), or the NVMe temperature warning bit | WD Blue and WD Black sheets give 0 to 60 °C operating; failure rates rise at the hot end of that range (Pinheiro et al. 2007), so the HDD warning comes before the limit. Kingston KC600 and KC3000 sheets give 0 to 70 °C. |
| Sin dato | The drive does not return a SMART status | Missing data is not health. |
| Bien | None of the above | |

### Alternatives

- Text in Grafana value mappings only: the console and the alerts would need their own copy of the words and the
  thresholds would live in three places.
- A per-host history file for the trend: Prometheus already keeps the history; a second store could disagree.
- `wmi` Python package for the Windows lookup: under 1,000 stars; pywin32 (5,641 stars on 2026-12-08, PSF-2.0, the
  maintained Windows API binding) owns COM and `DeviceIoControl`.

### Consequences

- A stale host keeps its last labels in the node-exporter textfile; "Leído hace" turns red after one hour.
- A location lookup failure of any kind (WMI, pywin32 missing, a lettered volume that cannot be mapped, sysfs) publishes
  `location="sin dato"` and `drive_health_location_success 0`; health is still published.
- History before 2026-12-08 has no `drive_health_defects`, so the first week's trend covers less than 7 days.

### Verification

`uv run --project tools/drive-health pytest` (state per threshold, labels, location lookup on Linux and Windows
shapes, failed lookup), `drive-health show` on each host, then `drive_health_verdict` in Prometheus and the dashboard.
