# PostgreSQL hot-statement alert

## Context

The shared PostgreSQL (`main-storage_postgres`) runs on the 2-CPU Swarm manager. On 2026-12-08 its container CPU had risen from about 0.07 cores (2026-12-01) to 0.30-0.45 cores, and the manager's CPU pressure (PSI some) read 44-60 %. Connections were not the problem: the 7-day peak was 77 of `max_connections = 100`, and the server had not restarted since 2026-11-06.

`pg_stat_statements` (exported by `postgres-exporter` as `pg_stat_statements_seconds_total`) showed one statement holding 0.28 backend-seconds per second, about 75 % of all statement time on the instance. It was a recurring anti-join from an agent message bus that scans each recipient's whole mailbox history and almost always finds nothing (0 rows affected over 71,859 calls). Its mean time grew from 0.42 s to 1.32 s per call in seven days as the table grew, and its table had been sequentially scanned 590,960 times, reading 34.4 billion tuples. The owning application replaced the query with an indexed candidate table in its own release; nothing in monitoring had flagged the growth.

The existing alerts cover backups, role connection limits and node CPU pressure. CPU pressure on the manager names no consumer, and a single growing query reaches the node alert only after it has taken a large share of the CPU.

## Decision

- Add group `postgres-statement-load` to `stacks/main/configs/prometheus/alert.rules`:
  - recording rule `pg:statement_seconds:rate30m`: `sum by (datname, user, queryid)` of the 30-minute rate of `pg_stat_statements_seconds_total`;
  - alert `PostgreSQLStatementHot`: above 0.1 backend-seconds per second for 30 minutes, `severity: warning`, `tier: maintenance`, with this ADR as `runbook_url`.
- 0.1 s/s is execution time summed over all backends (CPU plus lock and I/O waits), comparable to 5 % of the manager's two cores when it is CPU-bound. A steady load fires after 30 to 60 minutes, sooner the further it is above the threshold (about 41 minutes at 0.3 s/s). On 2026-12-08 the next heaviest statement used 0.011 s/s, so ordinary workloads stay an order of magnitude below the threshold and a bad one crosses it.
- The alert names the database, role and `queryid`. The statement text is read from `pg_stat_statements` in a database that has the extension installed; the exporter does not carry query text as a label.
- Routing is unchanged (Prometheus to Alertmanager, single routine webhook receiver). Loading follows the existing `prometheus_rules` config: a new `CONFIG_VERSION` and a service update of `main-traefik_prometheus`, without a daemon restart.

## Alternatives

- Alert on container CPU of PostgreSQL: rejected, it does not say which application or statement to fix.
- Alert on mean time per call: rejected, a slow but rare statement is harmless, and a fast statement called in a loop is not caught.
- Raise `max_connections` or add a server-side statement timeout: rejected, neither was the bottleneck and a timeout would turn a slow repair query into failures in the owning application.

## Consequences

- One series per statement that the exporter reports. The exporter exports only the top 100 statements by cumulative execution time, so a newly hot statement is invisible until its lifetime total enters that list; on long-lived statistics that can take hours.
- A `pg_stat_statements_reset()` resets counters; `rate` handles the reset inside its window, and a statement that drops out of the top 100 loses its series.
- The alert does not fix anything: the owning application changes its query or index through its own release.

## Verification

- `tests/prometheus/postgres-statement-load-alerts.test.yml`: 0.3 s/s fires after the hold, 0.05 s/s stays silent, a 15-minute burst at 0.3 s/s does not fire (a burst above about 0.4 s/s would).
- After loading, `pg:statement_seconds:rate30m` must return series in Prometheus, and the alert state must match the live load at the time (on 2026-12-08, before the owning release, it fires for the bus reconciliation statement; after the release it must clear within an hour).

## Rollback

Remove the group, bump `CONFIG_VERSION` and update `main-traefik_prometheus`.
