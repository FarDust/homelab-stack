# Inpainter data API deployment

## Context

Inpainter clients need per-user sync across devices. The Android, desktop and web clients use the same private API.
The application owns sync semantics, database row isolation and the additive migration. This stack owns the runtime
wiring and routing contract.

## Decision

Deploy a single API replica on a non-ephemeral light-tier node. Use the reviewed stack on `origin/main`, the signed
application release's immutable image digest and its versioned external Swarm DSN secret. Require the versioned
image and digest separately so a missing digest cannot silently admit a mutable tag. Provision database and
identity objects via the canonical cluster tooling and Trust Agent. The router uses `LOCAL_DOMAIN`, restricted to
the existing private ingress. It stays unregistered by default so the container can qualify without changing the
HTTPS surface. Only the configured web client origin may make cross-origin requests. Readiness checks PostgreSQL.
Application HTTP requests require the application's OIDC audience and role.

Use a 96 MiB memory reservation and a 384 MiB memory limit. Swarm has no independent per-task swap setting.
The node's existing swap policy applies. This stack leaves the node policy unchanged.

## Alternatives

- An untracked manager-side manifest bypasses review and gives the cluster deployment tool no canonical source.
- A public ingress or a shared application account would expand the access boundary beyond private, per-user sync.
- Bundling the API with the static client would couple independent release and rollback cycles.

## Verification and rollback

Run the repository's Compose validation. Match the resulting image and digest to the signed release receipt.
Verify the private edge policy while preparing rollout, then verify inside access and outside denial before
enabling the client flag. With the first release running, verify health, PostgreSQL readiness and the migration
receipt. Roll back if readiness fails even while the Swarm task is healthy.
Use distinct QA subjects to verify that one user's sync records stay invisible to the other. Check auth and CORS
in a clean browser session before evaluating the client flag for the intended user. Keep the feature dark until
the checks pass.

Roll subsequent updates back to the previous verified digest. A first-release rollback withdraws the API route
and workload with the client flag disabled. Keep the database, migration and secret; an application rollback
does not downgrade the database.
