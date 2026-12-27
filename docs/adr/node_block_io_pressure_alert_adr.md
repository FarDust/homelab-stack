# Node block-I/O pressure alert with named container writers

## Context

On 2026-12-22 between 21:25Z and 21:42Z the build node's docker volume (`/var/lib/docker`, a device-mapper volume on a rotational disk with an SSD cache) sat at 100 % utilisation, I/O pressure (PSI some) was 50 to 90 %, dockerd healthchecks timed out and Swarm restarted about ten services. `HostIoPressureSustained` (30 % for 30 minutes, `hdd_node_io_budget_adr.md`) cannot fire inside a 17 minute event, and the writer could not be named afterwards.

cAdvisor already runs as a global service (`main-monitoring_cadvisor`) and `prometheus.yml` scrapes it per task (`tasks.cadvisor`), so per-container disk series already exist for every node. The instrumentation gap was narrower than "no cAdvisor on the node":

- The scrape `instance` is the task's overlay address, which changes on every task restart. The build node's cAdvisor was at one address until 21:29Z and at another from about 21:42Z (its own healthcheck failed in the event and the task was replaced), so a query by the node-exporter address found nothing.
- Nothing correlated I/O pressure with the writers, and nothing fired inside the event.

Evidence from the cAdvisor series before the gap (21:15Z to 21:29Z, cumulative `container_fs_writes_bytes_total` increase) names the writers of the first part of the event: two CI job containers (`il-*` names; 25.8 GB and 19.0 GB in 14 minutes), then the netdata parent, a lane database and Loki far behind (about 1 GB or less). The window from 21:29Z to 21:42Z has no cAdvisor data because the task was down.

## Decision

- Load group `node-block-io-pressure` in `stacks/main/configs/prometheus/alert.rules`:
  - recording rule `node:io_psi_some_pct:rate1m`: 100 x the 1 minute rate of `node_pressure_io_waiting_seconds_total`, joined to `node_uname_info` on `job` and `instance` so each series carries `nodename` (the pattern of `build_node_cpu_pressure_alert_adr.md`);
  - recording rules `container:fs_writes_bytes:rate2m` and `container:fs_reads_bytes:rate2m`: per container name, the busiest device (`max by (name)`) of the 2 minute rate of `container_fs_writes_bytes_total` and `container_fs_reads_bytes_total`. cAdvisor reports the same I/O on every layer of a stacked device (dm-5, the origin disk and the cache disk), so summing devices would count it two or three times. `container_fs_io_time_seconds_total` is left out: on the build node every container on the docker volume reports the same value (it is the device's busy time), so it cannot rank containers;
  - alert `NodeBlockIoPressureHigh`: `node:io_psi_some_pct:rate1m > 40` for 3 minutes, `severity: warning`, `tier: maintenance`. The annotation uses the Prometheus template function `query` to list the top three container writers and readers at the moment the alert fires.
- 40 % sits above the 10 to 15 % of a busy but healthy node (one reading after the event, 2026-12-22 22:20Z) and below the 50 to 90 % that preceded the restarts; 3 minutes is short enough to fire inside a 17 minute event and long enough to skip a single burst of a lane job. Both numbers rest on one event: after loading, read the p95 of `node:io_psi_some_pct:rate1m` over a week per node and adjust the threshold only with that window.
- The writer list is cluster-wide: the series carry the scrape address, not the node name, and the address cannot be mapped to a node without a docker socket for Prometheus. During a node-level saturation the saturated node's writers dominate the ranking, and job and task names identify the service or lane. Group alerts by `nodename` for the node.
- No cAdvisor change is needed: the service keeps its existing limits and `housekeeping_interval`. The live probe below shows it counts a throwaway container's writes exactly.
- Loading uses the existing `prometheus_rules` Swarm config; Prometheus runs without `--web.enable-lifecycle`, so a new config version and a service update of `main-traefik_prometheus` load it (no daemon restart).

### Host service attribution (2026-12-27)

An admitted image import demonstrated a remaining gap: the daemon performing layer extraction was the dominant cgroup consumer (95.3% of logical-volume write bytes and 98.4% of reads in one 10-second sample), while the existing cAdvisor query returned no `docker.service` series. The later I/O window also showed a transient burst from the Netdata parent. The cause of the import pressure was proven independently by `io.stat` deltas; its successful completion did not imply immediate I/O recovery. The Netdata parent burst ended without intervention and its exact internal cause remains unproven.

Use the already-scraped Netdata `netdata_systemd_service_disk_io_KiB_persec_average` gauge, which carries `instance` as the node hostname, `service_name`, and separate `read`/`write` dimensions. The alert adds two node-scoped top-three host-service name lists over the preceding two minutes, collapsing duplicate series with `max` and excluding zero values. `abs` handles signed gauge conventions. Missing or idle telemetry gives `none reported`; PSI alone still controls the unchanged alert. This is an independent attribution view beside the existing container lists, not an additive device-total estimate.

Show names only for these service rankings: the deployed Netdata v2.12.3 [cgroup-v2 reader implementation](https://github.com/netdata/netdata/blob/0549a74d8493c32dcea87506ff8de6555ddf6905/src/collectors/cgroups.plugin/sys_fs_cgroup.c#L739-L774) sums `io.stat` rows across device layers, so magnitude can be inflated for stacked devices. The raw reported per-service values are useful to find a consumer, while direct cgroup deltas on the same logical device remain necessary to measure its share. Avoid another exporter or an unverified correction factor. No collector configuration or threshold changes.

Regression tests cover a host daemon that has no cAdvisor row, a negative write gauge, duplicate service series, zero activity, a higher-ranked service on another node, absent Netdata telemetry, and unchanged firing/resolving behavior. Rollback restores the previous alert annotation only; the existing rule group is retained.
## Alternatives

- Add a second cAdvisor or per-container `io.stat` sampling: rejected, `google/cadvisor` (first-party Google, more than 1,000 GitHub stars, Apache-2.0) is already deployed and scraped; a parallel sampler would duplicate it.
- Join writers to the node by scrape address or by `docker_swarm` service discovery: rejected, addresses change on every task restart and service discovery needs the docker socket in Prometheus (a privilege change outside this work).
- Lower `HostIoPressureSustained` to a few minutes: rejected, it is a node-level sustained warning with a different purpose and would stay without writer names.
- A Grafana-managed rule: rejected, the Prometheus group is where the neighbouring pressure alerts live and `query` in annotations is a Prometheus feature.

## Consequences

- One new warning per saturated node, routed like the other maintenance alerts; three new recording rules (one series per node, one per container name).
- If cAdvisor on the node is down during the event, the writer lists are empty; the alert still fires and the PSI series names the node (tested). Alert on cAdvisor absence separately if that matters.
- The join with `node_uname_info` drops a node-exporter series that has no `node_uname_info` (tested): the node then has no PSI series and no alert, the same property as the CPU pressure rules. Its absence is visible as a missing series of `node:io_psi_some_pct:rate1m`.
- Cumulative counters in cAdvisor are per container lifetime: a container that exits stops contributing, so the ranking shows live writers only.

## Verification

- `promtool check rules` and `promtool test rules tests/prometheus/node-block-io-pressure-alerts.test.yml` (CI job `check-main-monitoring`): below-threshold, firing, resolving, annotation text with ranked writers and readers, empty writer lists, the cgroup-root series without a name, the missing `node_uname_info` join, and the stacked-device case.
- Live probe, 2026-12-22 (before this change, against the deployed cAdvisor): a throwaway container wrote 150 MiB with `conv=fsync` on the build node; `container_fs_writes_bytes_total{device="/dev/dm-5"}` for it reached 157286400, equal to the container's cgroup `io.stat` `wbytes` for that device.
- Live after deployment (recorded in the operations notes once the rule group is loaded): `/api/v1/rules` lists group `node-block-io-pressure`; `node:io_psi_some_pct:rate1m` has one series per node; `container:fs_writes_bytes:rate2m` returns a probe container.

## Rollback

Redeploy the previous commit of `alert.rules` with `cluster-utils deploy service ... --bump-config`; the rule file loads without the group.
