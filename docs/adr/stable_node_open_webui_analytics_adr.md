# ADR: Open WebUI and Supabase analytics stay on a stable node

Date: 2026-12-29

## Context

Both services required only `load.tier == heavy`, which the ephemeral GPU node also matches. When the stable heavy node
missed its heartbeat under CPU load, Swarm moved them there, to a host with little free memory, and they stayed after the
stable node recovered.

## Decision

Add `node.labels.node.ephemeral != true` to both.

## Alternatives

- Move them back by hand after each event: repeats every time.
- A placement preference: Swarm preferences spread tasks and cannot prefer one node.

## Consequences and verification

- While the stable heavy node is down, both stay pending instead of running on the ephemeral node.
- After deploy each has one running task on the stable node. Contract test: `tests/test_zero_replica_service_recovery.py`.
