# Changelog

## 0.2.0

- Archive every GCS backup before contacting trust-agent or the Panel, so an outage there no longer lets the Panel delete a backup that has no archive copy.
- Rescue backups the Panel already deleted while GCS still holds the version.
- Compare size and CRC32C, and publish `pterodactyl_backup_unarchived_count`.
- Retry short trust-agent and Keycloak outages, and publish a failure when the key cannot be fetched.
- Run every hour instead of once a day.

## 0.1.0

- Initial release: archive-then-delete retention for GCS-backed Panel backups, freshness metrics.
