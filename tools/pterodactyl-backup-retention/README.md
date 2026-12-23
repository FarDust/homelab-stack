# Pterodactyl backup retention

Keeps the Panel at three backups (limit 3) while the GCS archive keeps everything: at 04:00 America/Santiago it archives complete GCS backups beyond the newest two to `pterodactyl-archive/<server-uuid>/`, verifies the archived size, and only then deletes the Panel record (the Panel deletes the live object). The 04:30 schedule then makes the third. Decision record: [ADR](../../docs/adr/pterodactyl_gcs_backup_proposal_adr.md).

- Dry run: `uv run --project tools/pterodactyl-backup-retention pterodactyl-backup-retention run` (set `PTERO_RETENTION_SERVER_ID`, `_SERVER_UUID`, `PTERO_RETENTION_BUCKET`, `_PANEL_URL`, `_TRUST_AGENT_URL`, `_TOKEN_URL`, `_CLIENT_SECRET_FILE`, `_METRICS_PATH`, plus `PTERO_RETENTION_UV` and `PTERO_RETENTION_PROJECT` for the unit; the unit reads them from `/etc/pterodactyl-backup-retention.env`).
- It refuses to delete unless the newest complete backup is under 30 hours old and exists in GCS with the recorded size; local (Wings) backups are only counted.
- Panel key: trust-agent custody via the `pterodactyl-backup-retention` Keycloak client (role `pterodactyl-client-key-consumer`); secret file `secrets/pterodactyl-backup-retention/oidc_client_secret`.
- Metrics (Node Exporter textfile `pterodactyl_backup.prom`): `pterodactyl_backup_newest_completed_timestamp_seconds`, `pterodactyl_backup_retention_last_run_success`, `..._last_run_timestamp_seconds`, `pterodactyl_backup_remote_count`, `pterodactyl_backup_local_count`.
- Install: copy `deploy/*.service|*.timer` to `/etc/systemd/system/` on the manager, `systemctl enable --now pterodactyl-backup-retention.timer`.
- Tests: `uv run --project tools/pterodactyl-backup-retention pytest tools/pterodactyl-backup-retention/tests`.
