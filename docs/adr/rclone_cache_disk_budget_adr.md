# rclone cache disk budget of the GPU node

- Status: accepted 2026-12-23
- Supersedes the caps and the floor of [ComfyUI rclone cache retention](comfyui_cache_retention_adr.md); its 7-day age stays

## Context

On 2026-12-23 the root disk of the GPU node had no free space for at least 40 minutes, and ComfyUI, Actual and Wealthfolio could not start. The rclone plugin keeps the cache of every volume on that disk.

Measured that day:

- Docker recorded a 48G cap, 168h and a 15G floor for the ComfyUI models volume. The plugin's state file held only `vfs_cache_mode=full` for all five ComfyUI volumes, so they had no cap, no floor and rclone's default age of 1 hour. Only `ollama_data` had limits (64G, 168h, no floor).
- rclone 1.75.2 treats a create request for a known volume as a no-op (`cmd/serve/docker/driver.go`, `Create`). That lets Docker's record and the plugin differ. How they came to differ on this node is inferred, not observed.
- The old declared caps added up to 133 GiB. Everything on the disk except the cache used about 257 GB, which left 34.6 GiB for caches and free space together.
- rclone compares `vfs_cache_min_free_space` with the space available to unprivileged users, so the ext4 reserve is already excluded.
- The cleaner runs every `vfs_cache_poll_interval` (default 1 minute). Over the limit, it also resets clean files that are open.

## Decision

Every rclone volume whose service can run on the GPU node declares a cap and the same floor of 6G, except `comfyui_data`. The caps add up to 27.1 GiB:

| Volume | Cap |
| --- | --- |
| `comfyui_models` | 23G |
| `ollama_data` | 2G |
| `comfyui_output`, `comfyui_custom_nodes`, `jupyter_tensorflow_shared_venvs_gcs_v3` | 512M each |
| `comfyui_data` | none, its cleaner is off (see below) |
| `comfyui_config`, `jupyter_tensorflow_shared_work_gcs_v2`, `open_webui_data` | 128M each |
| `open_terminal_persistent`, `ragflow_logs`, `browser_neko_brave_data`, `actual_data_backups` | 64M each |

- The models cap comes from the largest saved ComfyUI workflow, whose models add up to 24.4 GB (22.7 GiB). The next ones need 21.2 GB and 20.6 GB.
- `comfyui_data` (`comfyui/data`) is the parent directory of `comfyui_models` (`comfyui/data/models`), so both volumes use the same cache files. rclone loads every cached file under a volume's directory when it mounts it, and its cleaner then applies that volume's own limits to them, with its own view of what is old or waiting for upload. The cleaner of the parent is therefore off (`vfs_cache_poll_interval: 0s`), and only `comfyui_models` evicts. ComfyUI reads its models through `comfyui_models`; files outside `models/` that are read through the parent are never evicted and are not part of the total. Write models only through the mount of `comfyui_models`: its cleaner can remove a model that is being changed through the parent.
- `comfyui_models` and `ollama_data` are checked every 15 seconds, because a download at the observed 57 MB/s adds about 3.4 GB in a minute.
- `scripts/rclone_volume_limits.py check` compares Docker's record with the plugin's state and fails on a difference. A systemd timer on the node runs `publish` every hour, node-exporter picks up the result, and three alerts report a difference (`RcloneVolumeLimitsNotApplied`), a check that stopped (`RcloneVolumeLimitsCheckStale`) and a GPU node without any check (`RcloneVolumeLimitsMetricsMissing`). The check compares Docker with the plugin; it does not notice a volume that was never recreated after a compose change, because both then hold the same old options.
- This follows the operator's direction of 2026-12-23 for the cluster's AI models: the bucket is the central, shared store, and the node keeps only a bounded read-through copy.

## Alternatives

- **8G floor with an 18G models cap:** rejected. The largest workflow would evict its own models and download them again on every run.
- **A larger Ollama cap:** not possible on this disk today. No model had been loaded in the 30 hours before the measurement.
- **Another disk for the cache:** the plugin has one cache directory for all volumes, and the node's other disk had 21 GB free.

## Consequences

- An Ollama model larger than 2G is downloaded from the bucket again after its files are evicted, which is billed egress. A larger model can also be evicted while it loads. The low-end Ollama service uses the same definition, so its node gets the 2G cap when the volume is recreated there. Raise the cap when the disk has more room.
- When other data grows on the disk, the floor evicts cache first and models are downloaded again. The floor does not stop that other growth.
- A volume's cleaner does not evict files that wait for upload, so a large burst of new outputs can pass its cap until it is uploaded.
- Volumes created before this change keep their old options until they are recreated, see [the procedure](../troubleshoot/rclone.md#volume-options-that-never-took-effect).
- The cache of volumes that are not mounted is not cleaned. It was 1.2 GB on 2026-12-23.

## Verification

- `tests/test_rclone_cache_budget.py`: every volume of the node except the parent has a cap and the floor, the caps fit 27.5 GiB, the models cap holds the largest workflow, the cleaner of the parent is off, the check reports a limit the plugin never applied, and `release` refuses while the volume is in use or an upload is pending or unknown.
- `tests/prometheus/rclone-volume-limits-alerts.test.yml` covers the three alerts.
- On the node: `check` passes after the volumes are recreated, the cache of each volume stays under its cap, and at least 6G stays available.
