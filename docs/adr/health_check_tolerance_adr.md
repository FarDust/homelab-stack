# Health checks tolerate a daemon that cannot start them

Date: 2026-12-23. Status: accepted.

## Context

On 2026-12-23 Swarm replaced Firefly, the Olympus bridge, the Ollama text fallback and Keycloak as unhealthy. Between
22:01:34Z and 22:04:19Z the health logs of all four held the same Docker message, "timed out starting health check for
container", 30 s per attempt. Three of them showed it at 17:41-17:43Z too. The daemon could not start the check
process, so the applications were never tested. The node's disk was saturated at 22:01Z (io full avg300 34 %). The
times agree; that the disk was the cause is likely, not proven.

Three failures end a task after 90 s to 3 min of such a stall. The replacement then starts on the same busy node.

## Decision

- Olympus bridge, Ollama text fallback and the Pterodactyl panel: `retries: 10`, intervals unchanged.
- Firefly: the image's test, with `interval: 30s`, `timeout: 10s`, `retries: 10`. The image default was 5 s, 3 s and 3.
- Keycloak has its own owner and change; it is not part of this decision.

Ten failed attempts take at least 5 min, longer than the 3 min stall measured.

## Alternatives

- Remove the checks: rejected, a hung application would stay in service.
- Only remove the load: needed too, and tracked with the node's disk work. It does not cover the next stall.

## Consequences

A hung container is replaced after about 5 to 7 min instead of 15 s to 3 min. Traefik's own health checks still take a
dead backend out of rotation where a router defines them.

A new version that never becomes healthy also takes longer to roll back: about 10 min for Firefly and the panel, which stop
the old task first. Firefly sets no `test`, so an image without its own `HEALTHCHECK` would run unchecked; confirm after a
version change that the task reports a health state.

## Verification

`tests/test_health_check_tolerance.py`. After deploy, `docker service inspect` shows the new values.
Rollback: revert and redeploy the four services.
