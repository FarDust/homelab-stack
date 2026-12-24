# Authenticated write route for Marquez lineage

## Context

`marquez-api.${LOCAL_DOMAIN}` accepts lineage events without authentication, and several emitters still use it. Nodes outside the
Swarm (the agent-lifecycle CLI on remote hosts) need a route that identifies the sender. The caller side of this design is recorded
in the agent-lifecycle repository, `docs/adr/lineage_auth_adr.md`.

## Decision

- `marquez-lineage.${LOCAL_DOMAIN}` routes only `POST /api/v1/lineage` to Marquez, behind the `lineage-gate` forwardAuth middleware.
- `lineage-gate` is oauth2-proxy with bearer tokens only: `/oauth2/auth` answers 202 for a JWT that the `cluster-services` realm signed
  and whose audience is `marquez-lineage-gate`, and 401 for everything else. No extra audience is configured, so a valid token
  issued for another client of the realm is refused.
- The middleware is declared on the `marquez` service. Traefik's Swarm provider ignores every label of an enabled service without a
  port label, so the declaration on `lineage-gate` itself never loaded. `lineage-gate` has `traefik.enable=false` and no route of its own.
- The image is the `-alpine` variant pinned by digest: the default image is distroless and cannot run the `/ping` healthcheck.
- `trustForwardHeader` stays at its default (false); the decision uses only the `Authorization` header.

## Alternatives

- Add a port label to `lineage-gate`: loads the middleware, but Traefik also creates a default router to the proxy that nothing needs.
- Require a token on the existing `marquez-api` route: breaks the emitters that write without one; they migrate separately.
- Reuse the shared browser proxy: it accepts the `account` audience, which every client token of its realm carries.

## Consequences

- Until the other emitters migrate, the anonymous route remains, so this gate identifies senders and does not yet protect Marquez.
- The gate runs one replica next to Marquez. While it is down the write route answers 5xx, and callers keep events in their outbox.
- `LINEAGE_GATE_COOKIE_SECRET` is a secret-file variable: the live `.env` line reads `secrets/marquez-lineage/gate_cookie_secret`.

## Verification

- `tests/test_marquez_lineage_gate.py` checks the route, the middleware placement, the pinned image and that no extra audience is set.
- Behaviour of the pinned image with this configuration: no token, a token for another audience, a token from another key and an
  expired token answer 401; a token for `marquez-lineage-gate` answers 202.
- After deployment: 401 without a token and 201 with a node token on the write route; 404 for any other path or method.

## Rollback

Remove the write router, the middleware label and the `lineage-gate` service, then deploy `devtools-lineage`. The anonymous route is
not changed by either step.
