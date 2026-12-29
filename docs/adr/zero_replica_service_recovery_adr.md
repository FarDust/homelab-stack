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
- `max_attempts: 0` (unlimited): rejected; a real crash loop would restart forever and hide the fault from the
  crash-loop sentinel.

## Consequences

- The MinIO console of current community releases is reduced to the object browser.
- `condition: any` with `max_attempts: 10` in a 300 s window still ends at 0/1 after ten failures inside five
  minutes (a real crash loop). The window only limits which restarts are counted; Swarm schedules nothing after
  exhaustion. Recovery after fixing the cause: `uv run cluster-utils deploy service <name> --compose-file <stack>
  --stack-name <stack> --force`.
- Objects of the `k8s-hot` bucket were transitioned by ILM to the remote tier `GCS-K8S-COLD`; reading them needs
  egress to that tier (small GCS egress per read).
- The Chainguard `latest` digest moves; updates are a reviewed digest change, rehearsed on a copy of the volume.
- MLflow still depends on the image being present on the leader; a re-pull after a prune needs a fresh deploy with
  registry credentials. Excluding images that service specs reference from `docker-safe-prune` is the follow-up
  that removes this dependency.

## Verification

- Before the change: tar of `main-storage_minio_data` in the operator's `minio-backups` directory on the manager
  (`minio_data-20261201T185303Z.tar.gz`, sha256 `3f9cfb87...`). The Chainguard image served a copy of the volume
  with the production credentials on an internal network and listed 32 buckets, matching the 32 on disk. A full
  GET of every object in every bucket on the copy (MinIO verifies its bitrot checksums on read) and a 3 MiB
  PUT/GET round trip with matching sha256 are recorded in the PR; the only unreadable objects were the nine
  tiered `k8s-hot` objects, because the rehearsal network has no egress.
- `tests/test_zero_replica_service_recovery.py` checks the image pins, the restart policies and the placement.
- After deploy: each service 1/1; MinIO `/minio/health/live` 200 and 32 buckets; MLflow `/health` 200; Firecrawl
  worker reaches `playwright:3000`; the backup receipt reports `source_file_count` equal to the volume's file count.

## Rollback

- Firecrawl Playwright, Firefly upload backup, MLflow: `docker service rollback <service>` returns the previous
  spec; their images are still available.
- MinIO: the previous upstream image can no longer be pulled, so a spec rollback is not a recovery path. Roll
  forward to another Chainguard digest, or stop the service and restore the volume from the tar (verify its
  sha256 first). A newer MinIO binary may rewrite on-disk metadata as it heals or updates objects, so the tar,
  not the live volume, is the pre-change state.

## Addendum 2026-12-02: Japan trip backend

`apps-japan-trip-backend_backend` stood at 0/1 for four hours. Its last task logged a graceful uvicorn shutdown at
00:40:08Z (SIGTERM, exit 0, task state Complete); with `restart_policy.condition: on-failure` Swarm does not replace a
task that exits 0, so the service kept a desired replica and no task. The sender of the SIGTERM was not established
(Docker events no longer held it). The older Artifact Registry rejections of 2026-11-26 were not the present cause: the
image is pinned by digest and present on the manager.

Decision: the backend takes the same restart policy as Playwright and the Firefly upload backup (`condition: any`,
`delay: 5s`, `max_attempts: 10`, `window: 300s`). Recovery on 2026-12-02 04:43Z used `cluster-utils deploy service
backend --force` with the unchanged spec and digest (source bound to `origin/main`), 1/1 and `/healthz` 200 through the
public route. Rollback: `docker service rollback apps-japan-trip-backend_backend`, or revert this change and deploy.
Remaining failure mode: ten rapid exits inside the window still end at 0/1; that needs the crash cause, not a policy.

## Addendum 2026-12-04: interactive application services

The decision inbox API and the Japan trip assistant and MCP services remained at 0/1 after three consecutive
Docker health-check timeouts led to graceful exit zero. No task was pending. Each exact image was present at
the eligible node. Node CPU stalls coincided with the probe timeouts, and the initiating workload behind all the
pressure was not established. The recovery operation restarted only the three affected service slots using their
existing image and reviewed source. Changing the restart policy complements investigation of host saturation.

These three continuously running services use the same bounded restart policy as the Japan trip backend.
The image, resources, health check, placement, secrets, and update order stay as configured. The retry window
contains repeated failures while permitting recovery after a clean exit. The contract test checks the bounded
policy and the existing image and placement contracts.

For a live apply, render each stack with its approved environment, match the exact deployed digest, and deploy
only the affected service through cluster-utils. Verify the current task's health history after rollout, plus the
service's public health or protocol discovery endpoint. Revert the policy and redeploy with the same digest to
roll back. If a service is still on the previous policy during incident recovery, use the exact reviewed source
and a service-scoped force operation only while the target has no healthy replica.

## Addendum 2026-12-23: app-distribution origin

`apps-dist_web` (the nginx origin of the internal app-distribution repository) had no running task for about four
hours: its task exited 0 (state Complete), `restart_policy.condition: on-failure` does not replace a clean exit, and
Traefik answered 502 on the public route. The sender of the stop was not established. Decision: `web` takes the same
bounded policy as the services above (`condition: any`, `delay: 5s`, `max_attempts: 10`, `window: 300s`); image,
placement (storage-manager, off leader, off ephemeral), read-only volume layout and health check stay as they are. The
contract test `test_apps_dist_web_refills_its_slot_after_a_clean_exit` pins it. Rollback: revert the change and run
`cluster-utils deploy stack apps-dist`. The WebDAV publish host is a router of the same service, so one policy covers both.

## Addendum 2026-12-23: Pterodactyl panel

`hobby-gaming_panel` had no running task from about 22:06Z to 22:56Z: its task exited 0 and `on-failure` does not
replace a clean exit. A service-scoped forced update recovered it; the game server was not touched. Decision: the panel
takes `condition: any`, `max_attempts: 10` and `window: 300s` with `delay: 35s`. Its old policy had no attempt limit, and with
the usual 5 s delay a database that starts slowly could use up ten attempts. Wings keeps its policy. Contract test: `test_gaming_panel_refills_its_slot_after_a_clean_exit`. Rollback: revert and redeploy the panel.

## Amendment 2026-12-29: finance-compass

`apps-finance-compass_api` stayed at 0/1 from 2026-12-24 06:44 UTC: its task was stopped, exited 0 and `on-failure` did not
replace it. Both finance-compass services now use `condition: any` with 10 attempts, 35 s apart, so at most 9 restarts fall inside the 300 s window: in practice there is no cap, and a service that keeps failing is retried every 35 s.
