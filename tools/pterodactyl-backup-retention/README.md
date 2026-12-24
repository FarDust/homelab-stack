# Pterodactyl backup retention

Keeps the newest two backups in the Panel (limit 3) while the GCS archive keeps everything. Every hour it:

1. copies each GCS backup that has no archive copy to `pterodactyl-archive/<server-uuid>/` and checks size and CRC32C. This step needs only GCS, so a custody or Panel outage cannot stop it. It also rescues a version the Panel already deleted while the bucket keeps the noncurrent version;
2. then reads the Panel and deletes complete GCS backups beyond the newest two, only when a matching archive copy exists. The daily 04:30 backup adds a third until the next hourly run.

Decision record: [ADR](../../docs/adr/pterodactyl_gcs_backup_proposal_adr.md).

- Dry run: `uv run --project tools/pterodactyl-backup-retention pterodactyl-backup-retention run` (set `PTERO_RETENTION_SERVER_ID`, `_SERVER_UUID`, `PTERO_RETENTION_BUCKET`, `_PANEL_URL`, `_TRUST_AGENT_URL`, `_TOKEN_URL`, `_CLIENT_SECRET_FILE`, `_METRICS_PATH`, plus `PTERO_RETENTION_UV` and `PTERO_RETENTION_PROJECT` for the unit; the unit reads them from `/etc/pterodactyl-backup-retention.env`).
- It refuses to delete unless the newest complete backup is under 30 hours old and exists in GCS with the recorded size; local (Wings) backups are only counted.
- A failed run exits nonzero and publishes `last_run_success 0`; the next hourly run tries again. HTTP 502 from trust-agent usually means that its secret store is sealed or down.
- Panel key: trust-agent custody via the `pterodactyl-backup-retention` Keycloak client (role `pterodactyl-client-key-consumer`); secret file `secrets/pterodactyl-backup-retention/oidc_client_secret`.
- Metrics (Node Exporter textfile `pterodactyl_backup.prom`): `pterodactyl_backup_newest_completed_timestamp_seconds`, `pterodactyl_backup_retention_last_run_success`, `..._last_run_timestamp_seconds`, `pterodactyl_backup_remote_count`, `pterodactyl_backup_unarchived_count`, `pterodactyl_backup_local_count`.
- Install: copy `deploy/*.service|*.timer` to `/etc/systemd/system/` on the manager, `systemctl enable --now pterodactyl-backup-retention.timer`.
- Tests: `uv run --project tools/pterodactyl-backup-retention pytest tools/pterodactyl-backup-retention/tests`.
