# Langfuse web listens on every network

Status: accepted, 2026-12-29.
Applies to: `langfuse-web` in `stacks/llms/monitoring.yml`.
Test: `tests/test_langfuse_web_bind.py`.

## Context

The Langfuse address answered 502 most of the time while the container was healthy. The Next.js server binds to the
address that `HOSTNAME` resolves to, and Docker sets `HOSTNAME` to the container's own hostname. The service is on two overlay
networks, so it listened on its `traefik-public` address only. The service names no network for Traefik, and Traefik mostly
called the `traefik` address, which refused the connection.

The images used the floating tag `3`, which had moved since the last deploy. A deploy of the bind fix would also have
upgraded the web service, with its database migrations, and left the worker on the old version.

## Decision

- `HOSTNAME: 0.0.0.0` on `langfuse-web`, so either network address answers.
- Web and worker images carry the running version, 3.225.11, and its digest. Upgrade both together in a separate change.
- Web and worker stay off nodes labelled `node.ephemeral=true`, like the other application stacks. On 2026-12-29 the
  new web task started on one of them during a period of lost cluster heartbeats, could not reach the PostgreSQL pooler
  (Prisma P1001) and ended. Another ephemeral node then ran it without errors, so the rule is a placement policy and
  not a diagnosis of that node's network.

## Alternatives

- Add `traefik.swarm.network=traefik-public`: fixes the route only while the container hostname resolves to that address, which
  Docker does not promise.
- Remove one network: other services may reach Langfuse through either one.

## Verification

- The task runs on a node without the ephemeral label.
- `/api/public/health` and the sign-in page answer 200 through the public name, several times in a row.
- The service reports the same Langfuse version as before the deploy.

## Rollback

Remove only the `HOSTNAME` line and deploy `langfuse-web`. Keep the placement rule and both image pins: a full revert restores the tag `3`, and that
deploy would upgrade the web service.
