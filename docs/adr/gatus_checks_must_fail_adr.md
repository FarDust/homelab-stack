# Gatus probes follow the client path and must be able to fail

Status: accepted, 2026-12-16. Supersedes the first version of this ADR (same day), which pointed the Postgres probe at the
internal Swarm service name.
Applies to: `stacks/main/configs/gatus/config.yml` (generated), `stacks/main/configs/gatus/probes.yml`, service
`main-uptime_gatus`.
Implementation: `scripts/gatus_probes.py`; guard in `tests/test_gatus_config.py`.

## Context

The `Postgres TCP` check used `[STATUS] == 0`. For a TCP endpoint Gatus reports status 0 both when the connect succeeds and
when it fails, so the check could never fail. It reported `success=true` with a duration of about 10.007 s (Gatus's 10 s
client default) every minute: a connect timeout. Two defects stood behind the timeout:

- The Gatus service took its `INTERNAL_PORT` from `POSTGRES_INTERNAL_PORT` (5432), but the Traefik TCP entrypoint
  `host-internal` listens on `INTERNAL_PORT` (5578 by default), so nothing answered on the dialled port.
- A plain TCP connect cannot complete on an SNI-routed route anyway: Traefik waits for a TLS ClientHello.

The config also held only three checks while Traefik routes about 80 hostnames, and the first fix probed the internal service
name, which says nothing about what real clients experience. The monitor was also free to land on the ephemeral desktop node
(it moved to gabriel-pc-wsl during the first rollout).

## Decision

- Every primary probe reaches the service as a client does: the real hostname, through Traefik, with TLS verified.
  HTTP routers get `https://<host><path>` with `[CONNECTED] == true`, `[STATUS] < 500` (or an explicit status list and body
  assertion where `probes.yml` pins one: Grafana `/api/health`, Portainer `/api/status`), `[RESPONSE_TIME] < 3000` and
  `[CERTIFICATE_EXPIRATION] > 72h`. TCP routers get `tls://<host>:<entrypoint port>` (a TLS handshake with the route's SNI)
  with `[CONNECTED] == true`, `[CERTIFICATE_EXPIRATION] > 72h` and a response-time bound. Every probe has a 5 s timeout.
- The probes are generated from the Traefik router labels in `stacks/**` by `scripts/gatus_probes.py` (one per hostname), so a
  new router gets a probe on the next generation; `tests/test_gatus_config.py` fails when the file is stale or a router
  hostname has neither a probe nor a stated reason.
- Probes whose service is not running in the live Swarm stay in the config with `enabled: false` and the reason in
  `probes.yml` (`disabled`); services behind Sablier or at `replicas: 0` in the source are left out by the generator because a
  probe would wake or fail them.
- The internal Swarm path remains as one secondary probe in the group `diagnostic-internal-path` (Postgres service), never the
  primary signal.
- Gatus passes `INTERNAL_PORT` through from the Traefik entrypoint variable and stays off ephemeral nodes with
  `node.labels.node.ephemeral != true` (docs/node-labels.md).

## Alternatives considered

- Probe the internal service name (the first version of this ADR): rejected, it does not test the client path.
- Hand-written endpoint list: rejected, it had drifted to 3 of about 80 hostnames.
- A real Postgres protocol probe (SSLRequest, or `sslnegotiation=direct` with ALPN `postgresql`): Gatus `tls://` cannot set
  ALPN and sends no protocol bytes that Postgres would answer, so the TLS handshake is the deepest probe Gatus offers (the
  handshake with SNI completes through the route and presents the real certificate). A protocol-level probe needs a small
  sidecar (for example a blackbox-exporter TLS module or a script) and is a follow-up, not part of this change.
- Body assertions for every service: deferred; only services with a stable health endpoint are pinned.

## Consequences

- The status page now shows real client-path failures. On 2026-12-16 the first calibration run found, among running
  services: an expired `influx` certificate (expired 2026-07-12), `apps-pgpool` and `apps-pgpool-tx` closing the TLS
  handshake, `ontology-neo4j-bolt` with no certificate for its SNI, 502/503 from `jellyfin`, `jellyseerr`, `langfuse`, `n8n`
  and `actual-health`, and timeouts from `supabase-analytics`, `ollama` and `crowdsec-api`. Those probes stay red until the
  services are fixed; they are not excluded.
- About 94 probes at a 5 min interval (1 min for Grafana, Portainer and Postgres) is light load for the monitor.
- Adding a service means adding a router; regenerate with `scripts/gatus_probes.py generate`.

## Verification

- Negative tests on a throwaway Traefik and Gatus pair: a good certificate passes over https and tls; a 1-day certificate
  fails `[CERTIFICATE_EXPIRATION] > 72h`; a closed port, an unknown SNI (https and tls) fail `[CONNECTED]`; the old
  `[STATUS] == 0` on a closed TCP port still passes.
- Calibration against the live routers from a throwaway Gatus service on the cluster network before rollout.
- Live: the Postgres probe reports a real handshake time, the monitor runs on a non-ephemeral node, and the failing probes
  match the list above.
