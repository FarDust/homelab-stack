# Swarm replica deficit monitoring

Date: 2026-12-04. Status: proposed.

## Context

Three long-lived API services remained at `0/1` after health-check timeouts ended in clean exits. The running-container health series disappeared before the ten-minute alert could fire. Task churn cannot observe a service that stops creating tasks.

[Telegraf 1.37.3](https://github.com/influxdata/telegraf/blob/v1.37.3/plugins/inputs/docker/docker.go#L266-L297), [Telegraf 1.40.4](https://github.com/influxdata/telegraf/blob/v1.40.4/plugins/inputs/docker/gatherers.go#L119-L155) and [SwarmKit's built-in status](https://github.com/moby/swarmkit/blob/v2.1.1/manager/controlapi/service.go#L1016-L1035) all count recorded Running tasks without conditioning on node readiness. [SwarmKit v2.1.1](https://github.com/moby/swarmkit/blob/v2.1.1/manager/dispatcher/dispatcher.go#L44-L47) defaults to 24 hours before orphaning tasks on Down nodes. A replacement can be pending during this interval while the aggregate still shows a full service.

## Decision

Use the existing Node Exporter textfile collector and repository node-tool timer pattern. Docker SDK for Python owns Engine API negotiation and transport. The Prometheus Python client owns exposition and atomic file replacement. The projects had 7,222 and 4,384 GitHub stars respectively on 2026-12-04, both above the 1,000 threshold, and are maintained by Docker and Prometheus under Apache-2.0.

For replicated services count distinct slots whose desired and recorded task states are Running on a Ready node. A Down or Disconnected node contributes no slot. A missing or Unknown node makes the affected count incomplete unless another Ready task proves the same slot. A desired count of zero is idle. Exclude global services and jobs and ignore retiring tasks that overlap a replacement.

Require exactly one manager snapshot younger than three minutes. Its timestamp represents the start of a bounded collection. An API or I/O error leaves the previous timestamp unchanged. Alert after two minutes with stale, missing, or duplicate snapshots. A fresh snapshot reports a persistent deficit or incomplete pair after five minutes.

## Alternatives and consequences

Telegraf and native Swarm service counts share the Down-node limitation. cAdvisor cannot distinguish a failed scrape from an empty service. The specialist exporter evaluated had nine GitHub stars and no qualifying provider. The existing Telegraf health collector stays unchanged. The manager probe reads only through the local privileged Unix Docker socket and publishes only to the existing Node Exporter directory. It opens no listener. The Docker lists are separate reads, so the five-minute alert persistence absorbs ordinary scheduling transitions.

## Verification and rollout

The fixtures cover a Down worker still reported Running, a pending replacement, retiring tasks, idle and job services, unknown nodes, and unavailable telemetry. The named maintenance owner follows the [probe runbook](https://github.com/FarDust/homelab-stack/blob/main/tools/swarm-replica-probe/README.md) to install on one Ready manager and verify exactly one fresh producer. The systemd unit hides home directories, so the runbook keeps the interpreter under `/opt` and copies reinstalled dependencies out of the uv cache. On handoff, retire the old producer's exact textfile before seeding the replacement. Compare raw service, task and node records with the observed counts and check existing container-health coverage. The rule fixtures verify alerts fire and resolve in a disposable simulation.

## Rule config revision

Swarm config objects are immutable. Use the stack's revisioned config-name convention for the `prometheus_rules` object. Its `_v2` suffix creates a distinct rule config at the current shared `CONFIG_VERSION`, while the service reference, container path, main Prometheus config and every other attached config keep their existing values. Increment the local suffix when future changes to `alert.rules` need a separate rollout at the same shared epoch.

Once the single probe is confirmed fresh, render the reviewed `main-traefik` definition with the current operator inputs and check that only the rule config name and bytes differ for Prometheus. Use the existing service-scoped `cluster-utils deploy service prometheus` operation without bumping `CONFIG_VERSION`. Verify the loaded rule group and current producer in Prometheus and confirm the prior Swarm rule config is retained. If rollback is needed, restore the captured pre-update Prometheus spec only after confirming that Swarm's PreviousSpec and the retained configuration match it. For a durable source rollback, restore the previous rule bytes and their matching config name together.
