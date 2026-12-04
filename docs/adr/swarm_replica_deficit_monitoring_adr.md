# Swarm replica deficit monitoring

Date: 2026-12-04. Status: proposed.

## Context

Three long-lived API services remained at `0/1` after short health-check timeout sequences ended with clean exits. The host CPU pressure alert was firing. The running-container health series disappeared before the ten-minute container health alert could fire. Task churn does not detect a service that stops creating tasks.

## Decision

Use the desired and running counts from [the existing Telegraf 1.37.3 Docker input](https://github.com/influxdata/telegraf/blob/v1.37.3/plugins/inputs/docker/docker.go#L266-L341). Enable `gather_services` only in the single leader-labelled collector. The existing collector keeps its current health-only behavior on the other Linux nodes. The manager collector replaces the old health target on the leader, uses the existing Docker socket access, and shares the current private metrics network and scrape job. It adds no published port or database. Confirm the manager placement and scrape entries before using these alerts as evidence.

For replicated services, alert after five minutes when the desired count is positive and the running count is lower. A desired count of zero is valid at rest. Swarm jobs and global services use different completion and placement semantics. Report missing replica samples as unknown telemetry rather than converting them to zero or interpreting absence as healthy.

## Alternatives and consequences

Shortening the container-health alert still loses a series when the task exits. Inferring desired replicas from container counts cannot see a completely empty slot and misclassifies intentional scale-to-zero. The existing Telegraf input makes read calls for services, tasks and nodes once per scrape collection interval on the leader alone. The Docker socket already has the existing manager collector's privileges. This change does not add another steady-state manager socket consumer. Steady-state health coverage still expects exactly one collector per eligible node.

## Verification and rollout

Run `promtool check config`, `promtool check rules` and the Prometheus rule tests. `tests/prometheus/swarm-replica-alerts.test.yml` covers a `0/1` deficit, a short update, recovery to `1/1`, idle `0/0`, excluded jobs and missing telemetry. Before applying, verify the `swarm.leader` label on exactly one ready manager and render the two collector placements. After applying, check private scrape discovery, pair counts against `docker service ls`, verify the `0/0` and `1/1` cases, confirm existing container-health scrape coverage, and use an isolated fixture to prove the transition from deficit to recovery. An absent manager target or stale sample is an observability failure. Roll back collector placement and the Prometheus scrape and alerts together through the canonical deployment path if verification fails.
