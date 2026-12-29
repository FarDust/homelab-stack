# Changelog

## 0.1.0 - 2026-12-29

- First version: `scan`, `refresh`, `query`, `export`, `docker-sizes` and `schema`, a persistent SQLite index with
  documented views, JSON answers of schema version 1.0 and a static Linux binary.
  See [the decision record](../../docs/adr/disk_index_adr.md).
- A btrfs subvolume, or any other filesystem without a mount of its own, makes the answer partial and is named.
- The index records the filesystem of each root. A disk that is not mounted keeps its rows, which are then stale, and the
  scan fails.
- Protected data has no reclaimable bytes and says why, by the rules of node-retention.
