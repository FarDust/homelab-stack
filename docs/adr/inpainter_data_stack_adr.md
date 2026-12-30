# Inpainter data API deployment

## Context

Inpainter clients need per-user sync across devices. The Android, desktop and web clients use the same private API.
The application owns sync semantics, database row isolation and the additive migration. This stack owns the runtime
wiring and routing contract.

## Decision

### Time-limited upload reader

QA can inspect active nonprivate originals without a human sign-in. Keep the service issuer out of
the ordinary sync verifier. Supply its HTTPS issuer separately, with the API audience. Before rollout
of API 0.4.0 or later, provision two external, independently versioned, read-only Swarm entries:
the verified human owner (`issuer`, `subject`) and the service grant (`issuer`, `subject`, `azp`,
`expires_at`). Obtain the service subject from a verified token and bind the absolute expiry to
the Trust Agent enrollment. Keep both identifiers and all key material out of the stack and logs.
The reader has no ordinary user role or secret access. Credentials stay with the node's federated client.

An ordinary sync role for the machine would let it write. This deployment requires both mounts even
after expiration. Restarting the API cannot extend the grant. Revoke the client at the end of QA;
leave the expired grant in place until a separately authorized run needs a new version. To withdraw
the capability immediately, deploy the prior stack and digest together. Verify readiness, ordinary
sync, anonymous denial, rejection of ordinary routes with the machine token and rejection of a
different account on both delegated routes. Exercise a paged read and original integrity check.

### Original storage

For the verified original store, set the private endpoint and bucket through the deployment environment.
Before rollout, provision matching external access and secret key versions for a dedicated identity with
read and conditional write on its originals prefix and bucket listing for missing-key detection. Mount
only those two files as mode 0400 for the service UID. PostgreSQL retains the ownership record and
recovery copy. Check a synthetic upload and a byte-identical scoped object read before accepting rollout.
Restore the prior stack and image to roll back; preserve both stores. The route remains independently gated.

Deploy a single API replica on a non-ephemeral light-tier node. Use the reviewed stack on `origin/main`, the signed
application release's immutable image digest and its versioned external Swarm DSN secret. Require the versioned
image and digest separately so a missing digest cannot silently admit a mutable tag. Provision database and
identity objects via the canonical cluster tooling and Trust Agent. The router uses `LOCAL_DOMAIN`, restricted to
the existing private ingress. It stays unregistered by default so the container can qualify without changing the
HTTPS surface. Only the configured web client origin may make cross-origin requests. Readiness checks PostgreSQL.
Application HTTP requests require the application's OIDC audience and role.

For PostgreSQL, keep `sslmode=verify-full` in the managed DSN and set `PGSSLROOTCERT` to the image's OS CA
bundle at `/etc/ssl/certs/ca-certificates.crt`. asyncpg uses an explicit root CA path with this SSL mode.
This keeps hostname and certificate verification and gives the read-only container's non-root process a
readable CA path. See the [asyncpg connection reference](https://magicstack.github.io/asyncpg/current/api/index.html).
The immutable 0.1.0 image reproduced the missing-root error with the original settings. With the bundle set, the same image, network, DSN and query reported TLS active in `pg_stat_ssl`.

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
receipt. Verify that the managed connection uses TLS and that the image can read the configured CA bundle.
Roll back if readiness fails even while the Swarm task is healthy.
Use distinct QA subjects to verify that one user's sync records stay invisible to the other. Check auth and CORS
in a clean browser session before evaluating the client flag for the intended user. Keep the feature dark until
the checks pass.

Roll subsequent updates back to the previous verified digest. A first-release rollback withdraws the API route
and workload with the client flag disabled. Keep the database, migration and secret; an application rollback
does not downgrade the database.
