# Connection budget of the shared PostgreSQL

Status: accepted, 2026-12-29.
Applies to: `main-storage_postgres` and every client that keeps a pool on it.
Implementation: `stacks/main/storage.yml` (service `supavisor-apps`), `stacks/devtools/configs/lineage/marquez-config.yml`,
`stacks/main/configs/grafana/provisioning/alerting/behavioral_rules.yml`.
Tests: `tests/postgres/test_connection_budget.py`.
Related: [role limits and orphans](pooler_orphan_connection_limits_adr.md),
[idle session timeout](postgres_pooled_idle_session_adr.md).

## Context

The server has `max_connections = 100` with 10 slots reserved for superusers, so ordinary roles share 90. The hourly peak
of client backends was about 58 on 2026-12-24 and 81 to 89 on most hours from 2026-12-26 on: two new services had added five
sessions each, and the agent message bus had gone back from 2 sessions to 14 or more. On 2026-12-29 PostgreSQL refused
clients with `remaining connection slots are reserved` (SQLSTATE 53300): four refusals in the nine days before, more than
200 that day, almost all after 18:20 UTC. The refused roles included the agent message bus, the travel API, feature flags
and Grafana.

A quarter of the usable slots belonged to three fixed-size pools that were almost entirely idle:

| Client | Held | Most non-idle in 7 days (30 s samples) | Reason for the size |
| --- | --- | --- | --- |
| Marquez | 10 | 2 | no pool values set, so Dropwizard defaults: 10 idle, 100 maximum |
| `supavisor-apps` metadata | 10 | 1 | `DB_POOL_SIZE=10`, about one transaction every 30 s |
| `supavisor-k3s` metadata | 5 | 1 | `DB_POOL_SIZE=5` |

The Marquez maximum of 100 also let one service take every slot.

Keycloak has its own server (`keycloak-db`) with its own exporter. A sum of `pg_stat_activity_count` without a `job` filter
adds both servers and overstates this one.

## Decision

1. `supavisor-apps` keeps 3 metadata connections. This pool serves tenant lookups, not tenant traffic.
2. Marquez keeps 2 idle connections, starts with 1 and stops at 10.
3. The Marquez configuration gets a versioned Swarm config name, because Swarm configs are immutable.
4. Three Grafana-managed alerts: `pg_server_connections_near_limit` (over 85 % of the usable slots for 10 minutes, per server),
   `pg_connections_refused` (any refusal logged in 5 minutes) and `pg_exporter_missing` (a server without metrics for 10
   minutes). The refusal alert catches bursts shorter than a scrape. The first alert reads a 5-minute average: the raw count
   crosses the threshold so often that, replayed over three days with 3129 minutes above it, the raw count met the
   10-minute condition for 1597 minutes and changed state 167 times, the average for 3110 minutes and 43 times. A full
   server can refuse an exporter that reconnects, so the alert holds each server's last ratio for up to 30 minutes and
   groups by `job`, which stays the same when the exporter moves.
5. The older alert `pg_role_connections_near_limit` matches on `job` and `rolname`. It matched on `rolname` alone, and every
   evaluation failed from the day the second exporter arrived (2026-12-24), because the built-in `pg_*` roles
   exist on both servers.
6. Rule for a new client: set the pool's minimum and maximum explicitly, keep the idle minimum at 2 or less per replica, and
   count replicas times maximum against the free slots before the deploy.

The agent message bus is the largest single holder (14 to 21). Its owner reduces its idle retention in its own release.

## Alternatives considered

- Raise `max_connections`: needs a PostgreSQL restart, which drops every client on the server, and leaves the idle pools in
  place. It stays available as a separate decision if the working load, not idle sessions, approaches the limit.
- Lower `idle_session_timeout`: kills sessions that pools still own and causes reconnect errors (see the related ADR).
- Terminate idle sessions: the pools open them again at once.
- Shrink `supavisor-k3s` too: it would free 2 or 3 slots and needs a restart of the pooler in front of the Kubernetes
  datastore. Left unchanged; do it together with the next planned change of that service.

## Consequences

- About 15 slots return to the shared budget.
- A burst of lineage writes above 10 parallel requests waits up to 30 seconds for a Marquez connection instead of opening
  more backends.
- Deploying `supavisor-apps` closes the sessions of its tenants (Langfuse and Grafana) for the length of the task change.

## Deploy

Deploy one service at a time with `cluster-utils deploy service`: `supavisor-apps`, then `marquez`, then `grafana` with
`--bump-config`, which its rules file needs. Keep to single services. A deploy of the whole storage stack renames the
configs of PostgreSQL to the current `CONFIG_VERSION` and restarts the shared server.

## Verification

- `sum by (usename) (pg_stat_activity_count{job="postgres-exporter",backend_type="client backend"})` shows at most 3 for
  `supavisor_apps` and 2 for an idle `marquez`.
- No `remaining connection slots` line in the PostgreSQL log for 15 minutes after the deploy.
- The three alert rules are listed as healthy in Grafana.

## Rollback

Revert the change and deploy the same three services again, one at a time. Add the three rule uids to `deleteRules`, because
Grafana keeps provisioned rules in its database.
