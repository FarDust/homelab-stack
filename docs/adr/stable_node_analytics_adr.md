# ADR: Supabase analytics stays on a stable node

Date: 2026-12-29

## Context

The service required only `load.tier == heavy`, which the ephemeral GPU node also matches. When the stable heavy node
missed its heartbeat, Swarm moved it there and it stayed after the stable node recovered.

## Decision

Add `node.labels.node.ephemeral != true`.

Open WebUI is left without this constraint for now: its image is not on the stable node and that node's Docker disk had
no room for a calm pull, so a constraint would force the pull on the next stack deploy. Revisit with a planned,
pre-pulled move once the disk has room.

## Alternatives

- Move it back by hand after each event: repeats every time.
- A placement preference: Swarm preferences spread tasks and cannot prefer one node.

## Consequences and verification

While the stable heavy node is down, analytics stays pending. After deploy it has one running task on the stable node.
Contract test: `tests/test_zero_replica_service_recovery.py`.
