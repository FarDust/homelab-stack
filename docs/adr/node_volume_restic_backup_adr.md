# Encrypted off-host backup of node-local volumes with restic

- Status: accepted
- Date: 2026-12-08
- Implementation: `stacks/main/backup.yml`, `stacks/main/configs/backup/volume-backup.sh`, `stacks/main/configs/backup/mongodb-dump.sh`, `stacks/main/configs/backup/clickhouse-dump.sh`, alert rules `NodeVolumeBackup*` and `DatabaseDumpFailed` in `stacks/main/configs/prometheus/alert.rules`

## Context

The storage node's only spinning disk holds the Docker root, and with it the only copy of most node-local volumes: OpenBao (file storage), n8n's local state, Neo4j, Qdrant, Redis, RustFS, CrowdSec, OpenCode, Factorio saves, Jackett, Alertmanager, Pterodactyl Wings configuration, OpenSearch and the Netdata configuration. The disk reports a growing count of uncorrectable reads. Before this change only the PostgreSQL databases had automatic off-host backups (`main-maintenance_*-db-backup`, `pg_dump` into rclone volumes on GCS). Those archives are protected by GCS server-side encryption only.

Constraints:

- The failing disk must be read gently: no scans, no service or daemon restarts, low I/O priority.
- OpenBao runs `storage "file"`. Its documentation states that atomic snapshots exist only for Integrated Storage (`bao operator raft snapshot save`, `/sys/storage/raft/snapshot`) and recommends offline backups for other backends. Stopping OpenBao is a restart and is out of scope.
- Backup keys follow the workspace-backup custody pattern: trust-agent creates and holds the operational key (`backup_encryption_key_create`), and an independent recovery password held outside the cluster is added to every repository.
- The repository is public: bucket names and private identifiers stay in `.env`.

## Decision

1. Add the `main-backup` stack with three services on the storage node (labels `storage.manager == true`, `load.tier == heavy`, the same placement as `keycloak-db-backup`):
   - `volume-backup`: the official `restic/restic` image (pinned by digest) running busybox `crond` on the host network (egress only; an overlay attachment was rejected with exhausted addresses). Daily at 04:15 UTC it backs up each mounted volume as its own snapshot (`--host frost-fang --tag <volume>`), plus the database dump spool (tag `database-dumps`). Weekly (Sunday 05:45 UTC) it runs `restic check --read-data-subset=1/20`, restores the newest snapshot of OpenBao, the database dumps, n8n, Neo4j and RustFS (Image Review blobs, added 2026-12-23) into a tmpfs with `restore --verify`, and only after a clean check applies retention (`forget --keep-daily 7 --keep-weekly 5 --keep-monthly 12 --prune`).
   - `mongodb-dump`: the same `mongo` image digest as the server. Daily at 03:40 UTC it writes `mongodump --gzip --archive` plus per-collection counts into the host spool `/var/lib/node-volume-backup/spool` (healthy system disk). The password reaches `mongodump` through `--config` on a pipe and `mongosh` reads it from the secret file; neither appears in argv or the environment. On 2026-12-08 the server held no application databases (only `admin`, about 1 KiB dumped); its 461 MiB volume is journal and diagnostic data.
   - `clickhouse-dump`: the same ClickHouse image digest as the server. Daily at 03:50 UTC it writes `SHOW CREATE TABLE` for every non-system table and `FORMAT Native` data for MergeTree and Log tables, plus row counts, into the spool. The ClickHouse volume is about 62 GiB, of which about 61 GiB are the server's own `system.*_log` tables; the user data (Langfuse's `default` database) is about 23 MiB.
2. Encryption: restic encrypts on the client with AES-256 (CTR) and Poly1305-AES authentication, keys derived with scrypt. Symmetric 256-bit encryption keeps a 128-bit margin against Grover's algorithm, so the data at rest is post-quantum adequate; restic offers no algorithm choice. TLS to GCS is the transport layer and is not relied upon for confidentiality at rest.
3. Repository: `gs:<artifacts bucket>:/backups/frost-fang/volumes` (`southamerica-west1`, versioning and 7-day soft delete). The node's existing storage-worker key is bind-mounted read-only from the rclone plugin directory, so no second copy of the key is created.
4. Keys: the operational password is created by trust-agent for dataset `frost-fang-volumes` (added to the operator backup client's dataset claim) and delivered to the Swarm secret source `secrets/node-volume-backup/restic_password` on the manager by stdin. The shared recovery password of the workspace backups (held by the operator outside the cluster) is a second restic key on the repository. Restoring does not depend on OpenBao being alive.
5. OpenBao consistency: without an online snapshot API, the job copies the file store twice into a tmpfs and accepts the copy only when both trees hash identically (retries 5 times). The restore check unseals an isolated copy (no network) with the operator's unseal shares and reads a recent KV record.
6. Raw MongoDB and ClickHouse files, Keycloak PostgreSQL, Loki, Ollama models and `/srv/media` are not in this job: MongoDB and ClickHouse are covered by the logical dumps, Keycloak by `keycloak-db-backup`, Loki by `loki-sync`, the models are downloadable; `/srv/media` (383 GB of downloaded movies and TV) needs an explicit cost decision (about 11 USD a month at Standard prices).
7. I/O: each run waits until host `some avg60` I/O pressure is at most 60 (bounded to 90 minutes, then fails) and reads with `nice -n 19 ionice -c3`. A run the gate refuses records a failure for `io-gate`; each run that passes the gate records a success, so the failure ends there, and a gate without a success for 36 hours also shows as stale. Incremental runs only read changed files' metadata plus new content.

8. App repository (2026-12-23): `apps-dist_apps_dist_data` holds more data than the restore tmpfs. `VB_FDROID_TAGS` names volumes with a signed F-Droid repository; their weekly check streams files with `restic dump` and compares them with the SHA-256 values of the repository index, and the `drill` mode reads every APK. A dump that fails counts as unreadable even when its bytes match. Rules and restore steps: [app_distribution_internal_adr.md](app_distribution_internal_adr.md).
9. Size (2026-12-23): after each successful source the job publishes `node_volume_backup_source_bytes{source}` from `du`, right after restic walked the same tree.
10. Retired sources (2026-12-30): the metrics file names only configured sources: the mounted volumes, the dump spool, the I/O gate and the tags of the weekly check. On 2026-12-08 the spool tag changed from `main-storage_mongodb-dump` to `database-dumps`; the state of the old name stayed and `NodeVolumeBackupStale` fired for it although the MongoDB archive was in each daily snapshot. A configured source that fails keeps its series and its alert. The state files and the snapshots of an old name are not touched. When no volume is mounted at all, every backup series stays.

## Alternatives

- A larger restore tmpfs for the app repository: rejected; the container's memory limit is 1.5 GiB and the volume grows with every release. A restore onto the storage disk writes the same bytes to the failing disk each week.

- Extend `main-maintenance` instead of a new stack: rejected for now because that file carries other in-flight changes; the new stack uses the same patterns (config script, textfile metrics, Prometheus rules) and can be merged later.
- rclone volume as the restic repository: rejected for the documented plugin deadlock and non-durable `fsync` on `vfs_cache_mode=full` (see `loki_gcs_durability_adr.md`).
- Tar archives on the rclone volume like `loki-backup`: no client-side encryption, no deduplication, no built-in verification.
- Migrating OpenBao to Integrated Storage first, then using `raft snapshot` through trust-agent: the correct long-term path, but `bao operator migrate` needs OpenBao stopped. Planned for the disk replacement window; then a trust-agent operation can take atomic snapshots and this job can back up the snapshot file instead of the file tree.
- A Python implementation: the cluster's backup jobs run inside official images that only ship a POSIX shell (`restic/restic` is Alpine, `mongo` has bash); a Python runner needs a custom image, which the repository policy reserves for explicit approval. The scripts stay small, single-purpose and match `loki-backup.sh` and `postgres-backup.sh`.

- Delete the state files of a retired source: rejected; not publishing them has the same effect on the alert, and the last success of the old name stays readable on the node.
- Silence the alert or exclude the old name in the rule: rejected; the next rename would need another exception.

## Consequences

- Taking a volume out of the stack also takes away its alert, so the review of `backup.yml` is where a removal by mistake has to be noticed.
- The app repository adds about 1.6 GB of APKs (already compressed) and, each week, about 400 MB of egress for its sample; a full drill reads all of it once.
- Expected cost without it: the first snapshot set stores about 190 MiB; with retention the repository should stay below 2 GiB, about 0.06 USD a month at Standard prices, plus well under 0.10 USD of operations and weekly verification egress.
- Losing the storage node no longer loses these volumes. Recovery needs either the operational key (trust-agent custody or the Swarm secret source) or the independent recovery password.
- The storage-worker key can delete objects in the whole bucket; restic needs deletion for locks and pruning. Versioning plus soft delete give a bounded recovery window, not immutability.
- Crash-consistent copies (Neo4j, Qdrant, Redis, OpenSearch) rely on each engine's recovery on start; the restore checks start Neo4j and Qdrant on restored copies to prove it.

## Verification

- 2026-12-08: repository initialised; trust-agent custody created (`status=created`, then `skipped` on retry, fingerprint matched the manager secret file); the recovery password opens the repository.
- OpenBao snapshot restored, `restic restore --verify` passed for 252 files, an isolated OpenBao unsealed with three shares and read the custody record written minutes earlier.
- Neo4j started on a restored copy in an internal-only Docker network (Neo4j 5 shuts down at once with `--network none`): both databases online, 499 nodes and 908 relationships. Qdrant started without network and listed its three collections. The MongoDB dump restored into an isolated `mongod` (one admin user). The ClickHouse dump loaded into an isolated server: 8 of 9 tables match the row counts taken from the dump files; `observations` holds 12,052 of 12,053 rows because the file contains one duplicate sorting key that `ReplacingMergeTree` collapses (12,052 distinct keys in the file). n8n and Factorio files present.
- The deployed service ran `run` (17 sources) and `verify` (restores of OpenBao, database dumps, n8n, Neo4j) successfully.
- Failure paths are covered by `tests/test_node_backup_scripts.py`: a failed query, dump or volume copy records a failure and keeps the previous ClickHouse dump.
- Weekly `verify` mode and Prometheus alerts cover later runs; `node_volume_backup_last_run_success{kind,source}` `mongodb_dump_last_run_success` and `clickhouse_dump_last_run_success` are exported through the node textfile collector.
