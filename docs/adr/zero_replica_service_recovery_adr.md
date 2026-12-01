# Recovery of services left at 0/1 (MinIO, MLflow, Firecrawl Playwright, Firefly upload backup)

Date: 2026-12-01. Status: accepted.

## Context

On 2026-12-01 four replicated services showed `0/1` with no pending task. Swarm creates no replacement once a
slot's restart budget is spent, so each stayed down until a new service spec arrived.

| Service | Last task | Cause |
|---|---|---|
| `main-storage_minio` | Rejected about 2026-11-10 on the leader | `quay.io/minio/minio@sha256:14cea...` now answers "no such manifest" and `docker.io/minio/minio` answers "denied": the upstream community images were withdrawn. The image was no longer on the leader, so the re-pull failed until `max_attempts` was spent. |
| `ml-registry_mlflow` | Rejected about 2026-11-10 on the leader | The private image was pulled by digest only (no tag) and was no longer on the leader. The task re-pull carried no valid registry credential ("Unauthenticated request"); three rejects spent the budget. |
| `compute-execution_playwright` | Shut down 2026-11-29 04:02 UTC, exit 0, on the ephemeral GPU node | `restart_policy: on-failure` with `max_attempts: 3` and no window: a graceful exit 0 is not a failure and earlier node losses had used the attempts, so the slot was never refilled. |
| `productivity-finance_firefly-upload-backup` | Shut down 2026-11-07, exit 255 (three times), on the ephemeral GPU node | Same `on-failure` budget, exhausted by node losses. The live spec still had the pre-2026-10-13 placement; the storage-manager placement in `firefly_upload_backup_placement_adr.md` was committed but never deployed. |

All four are wanted running:

- MinIO holds 32 buckets (about 875 MB: RAGFlow knowledge-base buckets, the Langfuse `events` bucket and others) and is
  the S3 endpoint for Langfuse, n8n external storage and RAGFlow. `rustfs_single_node_storage_adr.md` states that
  RustFS does not replace it; no migration of these buckets has been made.
- MLflow is the tracking server for gpu-idle-lab and artifact-sync (`mlflow_oidc_auth_adr.md`).
- The Firecrawl Playwright service is the browser backend of `retrieval-web_firecrawl-worker` (running 2/2). It is
  unrelated to `llms-mcp_mcp-playwright`.
- The Firefly upload backup is a long-running service: it backs up and restore-tests the upload volume at start, writes
  a receipt, marks itself ready and sleeps.

Probable reason the two images vanished (inferred, not observed in a log): images pulled by digest only have no tag, so
`docker image prune --filter until=24h` in the leader's hourly `docker-safe-prune` treats them as dangling once no
container uses them.

## Decision

1. MinIO runs `cgr.dev/chainguard/minio:latest@sha256:fdbc0d5b...` (MinIO `RELEASE.2026-11-23T00-10-37Z`, AGPLv3, built
   from the community source by Chainguard, a high-reputation provider; the free tier publishes only `latest`, so the
   digest is the pin). The image runs as UID 65532 by default; the service sets `user: "0:0"` because the existing
   xl-single volume was written as root by the upstream image. Rewriting ownership of the data was rejected to leave
   the data untouched.
2. Long-running services that must always hold their slot use `restart_policy.condition: any` with `max_attempts: 10`
   and `window: 300s`: Firecrawl Playwright and the Firefly upload backup (its script exits 0 only with
   `BACKUP_ONCE=true`, which this service does not set).
3. Firecrawl Playwright persists the live shape set on 2026-10-13 (one replica, at most one per node, off the
   `load.tier == light` manager) and pins the image digest that is running there.
4. MLflow keeps its spec. Recovery pulls the image on the leader with the operator credential helper, tags it locally
   so it is no longer untagged, and redeploys through `cluster-utils`.
5. The Firefly upload backup is deployed with the committed storage-manager placement, so it mounts the volume the
   application uses.

## Alternatives

- Retire MinIO in favour of RustFS: rejected for now. RustFS is single-node without validated backup for
  irreplaceable data, and moving the buckets plus Langfuse, n8n and RAGFlow is a migration with its own ADR.
- Build MinIO from source into the private registry: works, but brings back the registry-credential failure seen on
  MLflow; Chainguard's public build avoids it.
- `bitnamilegacy/minio` or the `pgsty/minio` fork: legacy and unmaintained, or below the adoption bar.
- Raise `max_attempts` only: a graceful exit 0 still leaves an `on-failure` slot empty.

## Consequences

- The MinIO console of current community releases is reduced to the object browser.
- The Chainguard `latest` digest moves; updates are a reviewed digest change, rehearsed on a copy of the volume.
- MLflow still depends on the image being present on the leader; a re-pull after a prune needs a fresh deploy with
  registry credentials. Excluding images that service specs reference from `docker-safe-prune` is the follow-up
  that removes this dependency.

## Verification

- Before the change: tar of `main-storage_minio_data` in the operator's `minio-backups` directory on the manager
  (`minio_data-20261201T185303Z.tar.gz`, sha256 `3f9cfb87...`). The Chainguard image served a copy of the volume
  with the production credentials on an internal network and listed 32 buckets, matching the 32 on disk.
- `tests/test_zero_replica_service_recovery.py` checks the image pins, the restart policies and the placement.
- After deploy: each service 1/1; MinIO `/minio/health/live` 200 and 32 buckets; MLflow `/health` 200; Firecrawl
  worker reaches `playwright:3000`; the backup receipt reports `source_file_count` equal to the volume's file count.

## Rollback

`docker service rollback <service>` returns the previous spec of each service. MinIO data is untouched by the image
change; the tar above restores it if needed.
