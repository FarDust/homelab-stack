# Cloudflare tunnel token as a file

Date: 2026-12-29. Status: accepted.

## Context

`cloudflared` accepts its tunnel token as an argument, an environment variable or a file. Arguments are visible to every
local process of a node, and `docker service inspect` prints both the arguments and the environment of a service. A systemd
unit file is world-readable by default. Only the file form keeps the value out of those places.

## Decision

- The Swarm service mounts the token as the secret `cloudflare_n8n_tunnel_token`, readable only by the user of the image
  (65532), and starts with `--token-file /run/secrets/cloudflare_n8n_tunnel_token`.
- `CLOUDFLARE_N8N_TUNNEL_TOKEN` leaves the environment contract and `.env.example`. The source file under `secrets/` stays.
- A systemd connector uses `--token-file` with a file of mode 0600 owned by the user of the unit.

## Alternatives

- `TUNNEL_TOKEN` in the environment: out of the arguments, but still printed by `docker service inspect`.
- A locally managed tunnel with a credentials file: moves the ingress rules out of the dashboard, a larger change with no
  benefit for this problem.

## Consequences

- The first deployment recreates the only connector, so the tunnel is down for some seconds.
- The token itself does not change. Rotation is a separate decision.
- A new token needs a new `CONFIG_VERSION`, because Swarm secrets are immutable.
- Cloudflare tunnel tokens are a symmetric secret issued by the vendor; there is no post-quantum option to choose here.

## Rollout and rollback

1. Deploy `security/vendor` with the canonical tooling and wait for the service to converge.
2. Check that the connector registers its connections and that the service behind it answers through the tunnel.
3. Check that neither the arguments nor the environment of the service hold the token (look for the option names, not the value).
4. Remove the export from the live `.env`. This comes last, because the previous revision of `vendor.yml` needs it.

Rollback: deploy the previous revision of `vendor.yml` with the canonical tooling, with the export in place. The plan does not
rely on `docker service rollback`, which only returns to the last definition that Swarm kept.

## Verification

`tests/test_cloudflared_tunnel_token.py` fails if a stack passes a tunnel token by argument or environment.
