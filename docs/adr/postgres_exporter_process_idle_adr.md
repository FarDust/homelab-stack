# The PostgreSQL exporter sends no broken query

Date: 2026-12-29. Status: accepted.

## Context

The log of the shared PostgreSQL held 303,983 syntax errors. They came from `postgres-exporter` 0.18.0: the query of its
`process_idle` collector has a semicolon in the middle, so PostgreSQL refuses it. The stack enables that collector, which means one
error in the database log on every scrape. The metric `pg_process_idle_seconds` was never exported, and nothing reported it.

Upstream fixed the query in 0.18.1.

## Decision

- Run `postgres-exporter` 0.18.1, pinned by digest, in `stacks/main/monitoring.yml` and `stacks/main/identity-replica.yml`.
- Keep `--collector.process_idle` and every other option.

## Alternatives

- **Turn the collector off.** Rejected: it hides the fault and gives up a metric that shows idle connections.
- **A newer release.** Later: it can change option names. This change only repairs the query.

## Consequences

`pg_process_idle_seconds` appears as a new histogram, with labels for the state and the application. The exporter restarts once, so
its metrics have a gap of a few seconds.

## Verification

- Both versions ran against a throwaway PostgreSQL 16 with the options of the stack and three scrapes each: 0.18.0 caused three syntax
  errors, 0.18.1 none. The only difference in metric names is `pg_process_idle_seconds`.
- After the deployment, `pg_scrape_collector_success{collector="process_idle"}` is 1 and the database log gets no new
  `syntax error at or near ";"`.

## Rollback

Restore the 0.18.0 image. The errors in the database log return with it.
