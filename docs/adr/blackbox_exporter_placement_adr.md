# Blackbox Exporter placement, restart policy and zero-replica escalation

## Context

On 2026-12-16 `main-monitoring_blackbox-exporter` stayed at 0/1 for more than 13 hours, so every
blackbox probe was dead (`up{job="blackbox-exporter"} == 0`).

Timeline (UTC):

- 03:57-03:58 the Tailscale network of an ephemeral worker (WSL) failed: DNS timeouts against the
  tailnet resolver, memberlist suspects, heartbeats to the manager exceeded the deadline.
- 03:59:29-03:59:53 Swarm created three replacement tasks on the ephemeral node (the exporter had no
  placement constraint). The image was pinned by digest and absent from that node's cache after its
  restart, so each task sat in `preparing` while the pull could not resolve the registry.
- 04:04:13 the original task on the healthy worker shut down once the node session recovered.
- 04:21 the ephemeral node finished restarting; 04:24:26 all three tasks were rejected with
  `No such image: <image>@sha256:...`. The restart policy (`max_attempts: 3`, `window: 60s`) was
  exhausted, so Swarm stopped scheduling for good.
- 04:16 `service_down` (Prometheus, severity warning) and `SwarmReplicatedServiceUnderDesired`
  fired and kept firing; alert routing is Alertmanager to an n8n webhook with a 4 h repeat.

The digest was pullable from the registry at the time of diagnosis (HTTP 200, no rate limit); the
failure was local to the node, not the registry.

## Decision

1. Constrain the exporter with `node.labels.node.ephemeral != true`.
2. Remove `max_attempts` from its `restart_policy` and use `delay: 30s`, so a transient pull or
   network failure retries instead of giving up permanently.
3. Add `SwarmServiceNoRunningReplicas` (critical, tier core): desired replicas above zero and none
   running for 30 minutes, with a runbook line in the annotation.

## Alternatives

- Pre-pull the digest on ephemeral nodes at node start: proposed, not implemented (needs an
  ephemeral-node start hook; tracked as follow-up).
- A watchdog that redeploys stacks at 0/N: rejected for now; the restart policy plus the critical
  alert covers the same failure without a new moving part.
- Remove digest pinning: rejected; pinning gives reproducible rollbacks.

## Consequences

The exporter schedules only on non-ephemeral workers. Other stacks with the same restart policy and
no constraint carry the same risk; the new alert detects them within 30 minutes.

## Verification

`promtool check rules`, `promtool test rules tests/prometheus/swarm-replica-alerts.test.yml`
(zero-replica test), `tests/prometheus/*.test.yml`, and the live service reaching 1/1 with
`up{job="blackbox-exporter"} == 1`.
