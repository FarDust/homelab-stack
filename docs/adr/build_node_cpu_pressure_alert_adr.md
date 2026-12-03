# Build-node CPU pressure alert

## Context

The CI build node (`frost-fang`) ran its lane jobs at about 10 % CPU pressure with 3.35 of 6 cores busy on 2026-12-03. The CI gate admits jobs on declared cores while each admitted job runs flat out, and the gate ships the rule source for a pressure alert. The generic `HostCpuPressureSustained` (above 30 % for 30 minutes of a 15 minute rate, see `ollama_low_end_cpu_budget_adr.md`) is too slow and too coarse for the acceptance level of the CPU card: the p95 of CPU PSI "some" stays at or below 15 % over 60 minutes with three or more lane jobs.

## Decision

- Load group `build-node-cpu-pressure` in `stacks/main/configs/prometheus/alert.rules`:
  - recording rule `node:cpu_psi_some_pct:rate1m`: 100 x the 1 minute rate of `node_pressure_cpu_waiting_seconds_total`, joined to `node_uname_info` on `job` and `instance` (a second exporter job on the same address cannot make the match ambiguous) so each series carries `nodename` (one series per node);
  - recording rule `node:cpu_psi_some_pct:p95_60m`: the 60 minute p95 used by the acceptance check;
  - alert `BuildNodeCpuPressureHigh`: `nodename="frost-fang"` above 25 % for 5 minutes, `severity: warning`, `tier: maintenance`, with this ADR as `runbook_url`.
- 25 % for 5 minutes sits 10 points above the 15 % acceptance level, so ordinary bursts of a full lane do not page and sustained pressure does. Adjust the threshold only with a measured window.
- Routing is unchanged: Prometheus sends to Alertmanager, whose single route delivers to the routine webhook receiver; the alert needs no extra receiver.
- Loading uses the existing `prometheus_rules` Swarm config. Prometheus runs without `--web.enable-lifecycle`, so a new `CONFIG_VERSION` and a service update of `main-traefik_prometheus` load it (no daemon restart).

## Alternatives

- Lower the threshold of `HostCpuPressureSustained`: rejected, it would fire for every node (the manager sits above 30 % most of the day).
- Select the node by scrape address: rejected, addresses change; `node_uname_info{nodename}` does not.
- Enable the lifecycle endpoint for hot reload: rejected as an exposure change outside this card.

## Consequences

- A busy build node raises one warning per alert group; the recording rules add two series per node.
- The acceptance condition "three or more lane jobs" is a measurement-time check, not part of the rule: count the end rows of the CI gate ledger in the same 60 minutes and read `node:cpu_psi_some_pct:p95_60m` only when there are at least three. Prometheus has no series for lane jobs, so encoding it would need a new exporter.
- The p95 rule needs 60 minutes of history after loading before it is meaningful.

## Verification

- `promtool check rules` and `promtool test rules tests/prometheus/build-node-cpu-pressure-alerts.test.yml` (CI job `check-main-monitoring`, triggered by changes under `stacks/main/configs/prometheus/` and `tests/prometheus/` through the path filters of `validate-compose.yml`). The tests cover the alert, the per-node series, the p95 series and a same-address series from another job.
- Live: `/api/v1/rules` lists the group, and `node:cpu_psi_some_pct:rate1m` returns one series per node.

## Rollback

Redeploy the previous commit of `alert.rules` with `cluster-utils deploy service ... --bump-config`; the old rule file loads without the group.
