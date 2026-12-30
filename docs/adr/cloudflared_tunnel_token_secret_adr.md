# Cloudflare tunnel token as a file

Date: 2026-12-29. Status: accepted.

## Context

`cloudflared` accepts its tunnel token as an argument, an environment variable or a file. Arguments are visible to every
local process of a node, and `docker service inspect` prints both the arguments and the environment of a service.
Only the file form keeps the value out of those places.

## Decision

- The Swarm service mounts the token as the secret `cloudflare_n8n_tunnel_token`, readable only by the user of the image
  (65532), and starts with `--token-file /run/secrets/cloudflare_n8n_tunnel_token`.
- `CLOUDFLARE_N8N_TUNNEL_TOKEN` leaves the environment contract and `.env.example`. The source file under `secrets/` stays.
- The connector runs only on the stable nodes (`storage.manager`, not ephemeral), added 2026-12-29. It is the only way in from
  outside. Without a constraint it moved to an ephemeral node whose `traefik-public` network did not reach the node of the
  service behind it, and every outside request ended in a 502 after 30 seconds while the connector itself looked healthy.

## Alternatives

- `TUNNEL_TOKEN` in the environment: out of the arguments, but still printed by `docker service inspect`.
- A locally managed tunnel with a credentials file: moves the ingress rules out of the dashboard, a larger change with no
  benefit for this problem.

## Consequences

- The first deployment recreates the only connector, so the tunnel is down for some seconds.
- A new token needs a new `CONFIG_VERSION`, because Swarm secrets are immutable.
- Cloudflare tunnel tokens are a symmetric secret issued by the vendor; there is no post-quantum option to choose here.

## Rollout and rollback

1. Deploy `security/vendor` with the canonical tooling and wait for the service to converge.
2. Check that the connector registers its connections and that the service behind it answers through the tunnel.
3. Check that the definition of the service has no token option (look for the option names, not the value).
4. Remove the export from the live `.env`. This comes last, because the previous revision of `vendor.yml` needs it.

Rollback: deploy the previous revision of `vendor.yml` with the canonical tooling, with the export in place. The plan does not
rely on `docker service rollback`, which only returns to the last definition that Swarm kept.

## A connector installed on a node

`cloudflared service install` writes the token into the systemd unit, a file every local user can read, and it stays visible in the
arguments of the process. `host-config/cloudflared/token_to_file.py` moves it to `/etc/cloudflared/tunnel_token`, readable only by
root, and changes the unit to `--token-file`. The token itself stays the same.

1. `sudo python3 token_to_file.py` only checks that the unit has the expected form. The unit must be `Type=notify`, as
   `cloudflared service install` writes it: with another type a restart succeeds before the tunnel is connected, and a failed
   start would go unnoticed.
2. `sudo python3 token_to_file.py --apply` makes the change and restarts the service. The tunnel is down for some seconds. If the
   service does not start, or the tool is interrupted, it puts the old unit back and starts it again. Run this step over a
   connection that does not pass through the same tunnel.
3. After checking the services behind the tunnel, delete `/etc/cloudflared/cloudflared.service.before`. It still holds the token.

The tool uses only the Python standard library, because it runs as root on a node where no other tooling is installed for root.
It needs Python 3.12 or newer.

## Verification

`tests/test_cloudflared_token_to_file.py` covers the move, the return to the old unit and the cases the tool refuses.

`tests/test_cloudflared_tunnel_token.py` fails if a stack passes a tunnel token by argument or environment.
