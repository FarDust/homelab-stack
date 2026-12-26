# Decision Inbox migration-safe rollback

## Context

Decision Inbox applies Alembic migrations during normal server startup. A previous
image can read an additive newer schema while its migration tool cannot resolve
the newer revision. A Swarm automatic rollback to the original startup command
can therefore fail after the new image has successfully migrated the database.

## Decision

Expose the existing startup CLI argument through
`DECISION_INBOX_STARTUP_MIGRATION`. Its default, `--migrate`, preserves normal
startup behavior. The verified previous image can run with `--no-migrate`.

Before a schema-changing release, verify the backup and compatibility of the
previous image against the additive schema on an isolated restored database.
Deploy the previous image with `--no-migrate` while its original schema is still
live. Verify its readiness and the actual service command. Then deploy the new
image with `--migrate` through the canonical stack workflow. The new image applies
its transactional migration at startup, while Swarm's previous service
specification contains the tested old-image command that retains the newer
schema without attempting an unknown revision.

If Swarm rolls back, reconcile the canonical deployment environment to the
previous immutable image and `--no-migrate`, render the stack, and verify
readiness. Preserve the additive schema and application evidence. If the previous
image does not support the additive schema, use a forward correction or a
separately authorized recovery procedure.

## Alternatives

An unconditional automatic rollback to the old default command fails when the
old Alembic revision graph cannot resolve the newly applied revision. Requiring a
new migration service for every compatible release adds another privileged
runtime path although the application already owns transactional migrations.
A destructive schema downgrade would remove newly persisted application data.

## Consequences

A compatible rollback keeps the schema intact and uses the existing deployment
mechanism, OIDC configuration, resources, secrets and feature flags. The release
owner must establish the previous command before changing the image, and retain
the verified prior digest.

## Verification

Render the stack with the default argument and with each explicit argument.
Verify that only the API command changes relative to the previous render.
Rehearse the old-image read path and readiness against the migrated restored
backup. During rollout, read back the previous and current Swarm task commands,
application readiness, and schema revision.
