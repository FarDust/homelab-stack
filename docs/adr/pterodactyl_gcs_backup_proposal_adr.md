# Native Pterodactyl object-storage backups

## Context

Live game data and the mod's differential backup chain require local storage. Wings creates a temporary archive before uploading it. A live-world archive alone does not establish that a Minecraft world can be restored consistently. A separate completed mod backup chain supplies a recoverable world snapshot.

## Decision

Use the Panel's built-in S3 backup adapter against an S3-compatible object-storage endpoint. Scope a dedicated interoperability credential to the server's object namespace and hold it through the existing trust service; supply the Panel configuration as a Docker secret. Keep live game data local and place only Wings backup staging on a dedicated capacity-monitored disk. Keep the completed mod backup chain in the archive and ignore incomplete files. Use Panel's native daily schedule and backup limit; configure prefix-scoped lifecycle rules for noncurrent object versions and account for soft-delete retention.

Parameterize deployment-specific storage and secret identifiers in the host's protected runtime configuration. Preserve unrelated bucket lifecycle rules. Retain pre-upgrade database and application-key recovery material in the approved private custody location.

## Alternatives

A separate uploader or a FUSE mount adds another scheduling or acknowledgement boundary. The native S3 adapter was selected after multipart upload, scoped access and signed readback were tested. A raw live-world backup without a completed mod chain does not provide the same recovery evidence.

## Consequences and verification

The Panel and Wings releases are pinned by digest. Validate stack rendering and actual service mounts before rollout, then prove backup completion, a fresh cloud readback with checksum, integrity of the embedded mod chain and an isolated restore. Verify automatic scheduling separately from a manual schedule execution. A successful extraction is not proof that Minecraft will boot with the recovered world. Monitor staging capacity, the mod's local retention and cloud version/soft-delete growth; a size limit alone may not bound an oversized single full mod backup. Keep deployment-specific evidence and exact rollback material in the private operations record.

The host runtime must define `PTERODACTYL_PANEL_STORAGE_BUCKET`, `PTERODACTYL_PANEL_DB_SECRET`, `PTERODACTYL_DB_ROOT_SECRET`, and `PTERODACTYL_PANEL_DOTENV_SECRET` before rendering.

## Incident 2026-12-15: Panel fell back to local Wings backups

Context. The last GCS upload was 2026-11-07. `config('backups.default')` was `wings` and the `s3` disk had no bucket, endpoint, region or key. Commit 43d3c0f (2026-11-10) moved the Panel dotenv to a Swarm secret mounted at `/app/.env.production` (the rclone volume shadowed `/app/var/.env`) and built secret `v4` with only `APP_KEY` and `DB_*`; the backup driver variables (`APP_BACKUP_DRIVER=s3`, `AWS_*`, path-style flag) were never carried over. Proof level: configuration read from the live container before and after the fix (names and non-secret values), and the first backup after the fix landed in GCS.

Decision.
- Build the dotenv with `scripts/pterodactyl_panel_dotenv.py`: it copies the live dotenv, adds the backup driver variables and the HMAC read from Trust Agent custody (`GET /a2a/panel-hmac-custody`, admin identity, in memory) and creates a new Swarm secret (`pterodactyl-panel-dotenv-20261215-v5`) on stdin. `v4` is kept for rollback (`docker service update --secret-rm v5 --secret-add source=v4,target=/app/.env.production,uid=0,gid=101,mode=0440 hobby-gaming_panel`, and point `PTERODACTYL_PANEL_DOTENV_SECRET` back).
- Retention is at most three local Panel backups and unlimited remote copies. The Panel limit is 3 and counts every successful backup, so remote copies beyond the newest two are moved to `gs://<bucket>/pterodactyl-archive/<server-uuid>/` by `tools/pterodactyl-backup-retention` at 04:00 America/Santiago (before the 04:30 schedule makes the third), verified by size, and only then deleted from the Panel. Local Wings backups are counted, never deleted by the tool.
- The tool reads the Panel client key from Trust Agent custody as the dedicated Keycloak client `pterodactyl-backup-retention` (realm role `pterodactyl-client-key-consumer`); no plaintext key file is copied. It refuses to delete unless the newest complete backup is under 30 hours old and its GCS object exists with the recorded size.
- Alerts (Grafana, `Pterodactyl backups` group): newest GCS backup older than 30 hours, and retention failed or not run for 26 hours. The textfile metrics are `pterodactyl_backup_*` from the Node Exporter collector.

Alternatives. Panel-side automatic deletion at the limit removes the remote object with no archive, so it is avoided by keeping two records before the daily backup. A bucket lifecycle copy cannot copy before deletion. Raising the limit to a large number leaves unbounded Panel records; it was used only during the recovery.

Consequences and verification (2026-12-15). Backup `797d4cc2-8efe-4f22-9aac-12749b0553cd` (2,913,381,400 bytes) completed with the `s3` adapter and the same size appears in the server prefix. Retention archived `225b520d` and `b81e6689` with matching sizes before deleting their Panel records; `e9f6ba55` and `797d4cc2` remain. The local test backup `89903946` (duplicate of the verified GCS backup) and a 2023 Panel record whose file no longer existed were removed. Grafana rule delivery needs a `GRAFANA_CONFIG_VERSION` rollout of the shared stack, recorded separately from the committed rules.
