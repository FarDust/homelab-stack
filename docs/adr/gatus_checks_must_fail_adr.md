# Gatus checks must be able to fail

Status: accepted, 2026-12-16.
Applies to: `stacks/main/configs/gatus/config.yml`, service `main-uptime_gatus`.
Implementation: the config above; guard in `tests/test_gatus_config.py`.

## Context

The `Postgres TCP` check used `[STATUS] == 0`. For a TCP endpoint Gatus reports status 0 both when the
connect succeeds and when it fails, so the check could not fail. It reported `success=true` with a duration
of about 10.007 s every minute (Gatus's 10 s client default), which was in fact a connect timeout. The
target was `postgres.<local domain>`, the Traefik TCP route with SNI matching and TLS passthrough; a bare
TCP client sends no ClientHello, so the route never completes. The HTTP checks used `[STATUS] == 200`, which
does fail on a connect error but had no connection or response-time bound.

## Decision

- Every endpoint requires `[CONNECTED] == true` and a `[RESPONSE_TIME]` bound, and sets a 5 s client timeout.
- `Postgres TCP` connects to the Swarm service name on the shared `traefik` network instead of the ingress route.
- `tests/test_gatus_config.py` rejects an endpoint without these conditions and any `[STATUS] == 0`.

## Alternatives considered

- Keep the ingress target and send TLS: needs a Gatus SQL check with credentials; a connect is enough for liveness.
- Gatus `pg://` SQL endpoint: needs credentials in the config; rejected for a public repository.
- Prometheus blackbox only: Gatus is the human status page; its checks must be honest.

## Consequences

- A blocked or unreachable port now shows `success=false` within 5 s and fails the endpoint.
- Slow dependencies above the bound turn the endpoint red; bounds are deliberately generous.

## Verification

- Throwaway Gatus against a closed port: the old condition passes, the new one fails; real endpoints pass.
- Live, recorded after the rollout in the private deployment records: the Postgres check reports a real connect time, and a blocked-port test fails then recovers.
