# ADR: Neo4j starts as its own user

Date: 2026-12-29

## Context

`devtools-ontology_neo4j` was restarted as unhealthy several times in a row. The image entrypoint, started as root, runs
`chown -R neo4j:neo4j /var/lib/neo4j`. On overlay storage each changed file is copied into the container layer (about
170 MB per start). On a disk under I/O pressure that step alone outlasted the 210 s before Swarm replaced the task, so
each retry added the same writes again. No Neo4j log line appeared before the kill.

## Decision

- Run the service as `user: '7474:7474'`, so the entrypoint skips the recursive ownership change. `/data` and `/logs` are
  already owned by 7474:7474.
- Start period 300 s (was 60 s), because a start was measured above 210 s.

## Alternatives

- Only a longer start period: keeps the 170 MB of writes on every start.

## Consequences and verification

- A new empty volume takes its ownership from the image directory.
- After deploy the task is healthy, and the logs show Neo4j starting without the chown step.
- Rollback: remove `user` and restore `start_period: 60s`.
