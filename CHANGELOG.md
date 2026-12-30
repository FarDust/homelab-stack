# Changelog

## Unreleased

- 0.10.0: openGym as stack `apps-opengym`, with Keycloak sign-in, copies to RustFS, alerts and an externally supplied API image. The route is off until `OPENGYM_ROUTE_ENABLED=true`. See [the ADR](docs/adr/opengym_stack_adr.md).

- Compose 0.9.0: isolate the temporary upload reader's issuer and mount separate versions of the
  [owner binding and expiring grant](docs/adr/inpainter_data_stack_adr.md).

- Fix: a volume backup source that was renamed or removed leaves the metrics file, so `NodeVolumeBackupStale` no longer fires for
  it. A configured source that fails keeps its alert. See [the ADR](docs/adr/node_volume_restic_backup_adr.md).

- Alerts of `tools/node-retention`: the text now says that the disk figure counts all files, not only Docker, and that a stale prune may have run and failed. See
  [the node retention ADR](docs/adr/node_disk_retention_adr.md).

- `tools/node-retention` 0.25.1: two runs that publish metrics at the same moment both finish.

- `tools/node-retention` 0.25.0 reads one owner's list of data that stays, applies the memory rules for job trees only to memory, and records
  files, commits and owners before a tree goes. See [the list ADR](docs/adr/protected_data_list_adr.md).

- `tools/node-retention` 0.24.2: unpushed commits are kept unless a real Git server has them. See
  [the ADR](docs/adr/node_disk_retention_adr.md).

- Fix: a volume backup that disk pressure refused no longer alerts after a later run passed. See
  [the ADR](docs/adr/node_volume_restic_backup_adr.md).

- `host-config/cloudflared` moves the token of a connector installed on a node from its command line to a file only root can
  read. See [the ADR](docs/adr/cloudflared_tunnel_token_secret_adr.md).

- Fix: the Loki replica server gets 512M instead of 192M, from a measured peak of 391 MB. It holds the whole file list, which
  grew eightfold, and the kernel stopped it six times in a week. See [the ADR](docs/adr/loki_sync_memory_budget_adr.md).

- Fix: the tunnel connector stays on the stable nodes. See [the ADR](docs/adr/cloudflared_tunnel_token_secret_adr.md).

- Fix: `postgres-exporter` 0.18.1 replaces 0.18.0, which sent a broken query to PostgreSQL on every scrape. See
  [the ADR](docs/adr/postgres_exporter_process_idle_adr.md).

- Fix: the shared login middleware is defined on oauth2-proxy instead of Loki, so a Loki stop no longer takes down the routes of
  other stacks. See [the ADR](docs/adr/keycloak_two_instances_adr.md).

- Fix: Langfuse web and worker follow the application-stack rule and stay off ephemeral nodes.

- Fix: Langfuse web listens on both of its networks, which ends the 502 answers, and both Langfuse images are pinned. The
  PostgreSQL near-limit alert averages over 5 minutes again, and a missing PostgreSQL exporter raises its own alert. See
  [the bind ADR](docs/adr/langfuse_web_bind_adr.md).

- Fix: match the PostgreSQL role connection alert per server; it failed on every evaluation since a second exporter exists.

- Fix: return about 15 idle connections to the shared PostgreSQL by sizing the Marquez pool and the apps pooler metadata
  pool, and alert before and when the server refuses clients. See [the connection budget ADR](docs/adr/postgres_connection_budget_adr.md).

- `tools/node-retention` 0.21.0 removes unused tagged images by age and disk pressure, and collects tmpfs trees that a
  daily scan kept alive. `tools/open-prs-feed` 0.3.0 publishes the service images it needs. New alert
  `NodeRetentionDockerStillFull`. See [the node retention ADR](docs/adr/node_disk_retention_adr.md).

- 0.8.0: a user timer on the game node keeps the Pterodactyl game containers at a higher CPU weight than test containers; Open WebUI is no longer pinned off the ephemeral node until it can be moved with its image pre-pulled.

- 0.7.2: finance-compass refills its slots after a clean exit; Neo4j starts as its own user, without the recursive ownership change, with a 300 s start period. Supabase analytics stays off the ephemeral node.

- 0.7.1: Raise the app-distribution web memory limit to 256 MiB so served APKs stay in page cache instead of being re-read from disk on every range of a download.

- 0.7.0: Wire bucket-scoped original storage and a deployment-selected exact web sync origin. Set the new environment values and provision the external secret pair before deployment.

- Allow the GPU parent to select an owner-qualified immutable local adapter image through a typed dark deployment command, retaining the existing registry image for rollback. Raise the CPU worker's scheduling reservation to 10 GiB after the measured native synthetic peak. See the [private region worker ADR](docs/adr/comfyui_private_cpu_region_worker_adr.md).

- `tools/node-retention` 0.18.1: use the scoped Docker Engine build-cache disk usage API, preserving the existing
  prune policy while avoiding a whole-daemon filesystem scan. Document imported image custody before pruning.

- Fix: name the saturated node's host systemd I/O consumers in the existing block-I/O alert using the already-scraped Netdata metric. See [the alert ADR](docs/adr/node_block_io_pressure_alert_adr.md).

- Add a dark-by-default private CPU region worker using the same pinned native ComfyUI core, encrypted internal overlay and node-local input/output and read-only model volumes. See [the private region worker ADR](docs/adr/comfyui_private_cpu_region_worker_adr.md).

- Fix: keep Traefik access telemetry path-only by redacting URL queries before persistent queue and Loki ingestion, preserving ordinary access evidence. See [the logging ADR](docs/adr/traefik_oauth_log_redaction_adr.md).

- Fix: make the Decision Inbox startup migration argument explicit so an old compatible image can roll back without attempting an unknown schema revision. See [the rollback ADR](docs/adr/decision_inbox_migration_rollback_adr.md).

- Add an optional IPv4 client-path probe for managed desktop tunnel health, using the existing ingress alert route and private target configuration. See [the tunnel health ADR](docs/adr/desktop_tunnel_health_adr.md).

- Fix: preserve ComfyUI uploaded input references across same-node task replacement on a dedicated local persistent volume. See [the input durability ADR](docs/adr/comfyui_input_durability_adr.md).

- Keep `disk-cleanup`, `cadvisor`, `crowdsec`, `authelia-users` and `mcp-playwright` off roaming nodes, and `factorio` on the worker that holds its world. `factorio` in the file now matches the live service (one replica on a worker, same image digest). See `docs/adr/roaming_node_placement_adr.md`.

- Fix: size the Loki replica and GCS sync service for overlapping metadata walks (1G charged memory limit and 512M reservation), preserving schedules, source, retention and CPU. Verify the next overlap from cgroup refault and disk telemetry. See [the Loki sync memory budget ADR](docs/adr/loki_sync_memory_budget_adr.md).

- Add an optional read-only node-local ComfyUI checkpoint search root beside the existing shared model store. See [the local model storage ADR](docs/adr/comfyui_local_model_storage_adr.md).

- `tools/node-retention` 0.18.0: inspect Linux procfs references and mount aliases for a specific target. Negative results require a trusted PID namespace and complete observations; they do not authorize deletion. See `docs/adr/node_namespace_handle_inspection_adr.md`.
- Add the dark-by-default Image Review owner publication runtime and the exact existing Inpainter web CORS origin. See [the owner runtime ADR](docs/adr/image_review_owner_runtime_adr.md).

- Docs: add the runbook [Add a worker node](docs/runbooks/add-a-worker-node.md): host setup, network check, rclone plugin, join, labels and verification.
- Fix (safety): `tools/node-retention` 0.17.0 no longer skips an old malformed `start` row of the job ledger unless a later row proves that its job ended, and matches PR-tied directories by repository when the feed knows it (`tools/open-prs-feed` 0.2.0 publishes `covered_repos`, and can write through a dedicated SSH key restricted to `deploy/open-prs-feed-receive.sh`). See `docs/adr/node_disk_retention_adr.md`, amendment 0.17.0, and `docs/adr/open_prs_feed_adr.md`.
- Fix: `disk-cleanup` releases and prunes images only while node-retention's protected-image check on the node is fresh and clean (`node_retention_protected_images_ok`). Deploy node-retention 0.17.0 before this service.
- Add: the app-distribution volume is in the nightly off-host backup, with a weekly check and an on-demand `drill` that compare the APKs in the snapshot with the SHA-256 values of the signed index; a mismatch stops backup retention. See `docs/adr/app_distribution_internal_adr.md`.
- Add free-space alerts for the storage node's Docker data disk (under 25 GB warning, under 10 GB critical, Grafana) and `AppRepositoryVolumeLarge` on the new `node_volume_backup_source_bytes` metric.
- Docs: the repository builds as a Backstage TechDocs site (`catalog-info.yaml`, `mkdocs.yml`); the index moved from `docs/README.md` to `docs/index.md` and lists every decision record.
- Add the authenticated Marquez write route `marquez-lineage.${LOCAL_DOMAIN}` (`POST /api/v1/lineage` only) behind `lineage-gate`, a bearer-only oauth2-proxy that accepts tokens issued for `marquez-lineage-gate`. The anonymous API route is unchanged. New required secret-file variable `LINEAGE_GATE_COOKIE_SECRET`; the documented command for it and for `OAUTH2_PROXY_COOKIE_SECRET` now gives URL-safe base64, the only base64 form oauth2-proxy decodes. The regenerated Gatus probes accept a 404 at `/` for `health-tracker`, `image-review` and `inpainter-data`, which have no root route. See `docs/adr/lineage_write_gate_adr.md`.
- Add the stack `main-identity-replica`: a streaming standby of the Keycloak database on the other stable node, its exporter and three alerts (not replicating, more than 64 MB behind, unknown). Keycloak lists both servers and uses the writable one. Promotion is manual; the primary and the backup do not change and nothing restarts the primary. Needs the new secret file `secrets/keycloak/postgres_replication_password`. See `docs/adr/keycloak_db_standby_adr.md`.
- Record the vLLM Gemma service that has run since 2026-11-11: `vllm-gemma4-models` answers `/v1/models` from a static nginx list (image now pinned by digest) and `vllm-gemma4` has a `/health` healthcheck whose grace fits the Sablier window. The regenerated Gatus probes accept a 404 at `/` for `health-tracker`, `image-review` and `inpainter-data`, which have no root route. See `docs/adr/vllm_gemma4_read_routes_adr.md`.
- Keycloak and oauth2-proxy run two instances each, one per stable node. Keycloak clusters through its database, Traefik drops an instance that is not ready and keeps a browser on one instance by cookie, and the Docker health check no longer kills an instance that is only slow. Grafana warns when a copy has been missing for 10 minutes. Login still depends on the single `keycloak-db` and on the Swarm manager. See `docs/adr/keycloak_two_instances_adr.md`.
- Add `vision-generation_comfy-idle-release`: ComfyUI unloads its models after 10 minutes without a job (`COMFY_IDLE_RELEASE_S`), because idle models hold host commit on the GPU node. ComfyUI's image and flags are unchanged. See `docs/adr/comfyui_idle_release_adr.md`.
- Fix: `llms-speech-gpu_whisper` uses `restart_policy.condition: any`, so a clean exit during a node loss no longer leaves it at 0/1.
- Check the applied rclone volume limits every hour on the GPU node: `scripts/rclone_volume_limits.py publish`, the systemd units in `deploy/rclone-volume-limits/` and the alerts `RcloneVolumeLimitsNotApplied`, `RcloneVolumeLimitsCheckStale` and `RcloneVolumeLimitsMetricsMissing`.
- Add the Keycloak login alert: blackbox probes of the OIDC discovery and token endpoints through the public entry point, a Grafana rule group (`Identity login alerts`, `tier: core`) that reaches the broadcast contact point without Alertmanager and treats missing data as a failure, a zero-task rule for Keycloak, its database and oauth2-proxy, and mutual watching of Grafana and Alertmanager. Alertmanager leaves the ephemeral node and restarts without an attempt limit, the blackbox exporter is pinned to v0.29.1, and a paused egress exporter no longer blocks deploys of `main-monitoring` (`GCP_EGRESS_CREDENTIALS_FILE`). On 2026-12-23 login was down for minutes and no alert left the cluster because Alertmanager had been down for 12 h. See `docs/adr/identity_login_alert_adr.md`. Rollback: revert and redeploy the four services.
- Fix: the rclone volumes that can land on the GPU node get size caps and a shared 6G free-space floor (`comfyui_data` shares the cache of `comfyui_models` and has its cleaner off), so the caps together (27.1 GiB) fit its root disk. New `scripts/rclone_volume_limits.py`: `check` fails when the options Docker records are not the ones the rclone plugin applies, `release` drops leftover mount references so a volume can be recreated. See `docs/adr/rclone_cache_disk_budget_adr.md`.
- Add encrypted help requests to `apps-decision-inbox`: five Swarm secrets and the `FAMILY_HELP_*` variables, declared in the environment contract. Set every required variable in `.env` before the next deploy of this stack; a missing one stops the deploy.
- Add the n8n Gmail alert intake workflow (inactive): read-only `gmail.readonly` polling through the generic Google OAuth2 credential, sanitized structured events stored as rows of an n8n Data Table with dedupe, header-auth feed and ack webhooks for the team poller, failure events, fixture tests and a runbook. See `docs/adr/n8n_gmail_alert_intake_adr.md`.
- `tools/memory-guard` 0.7.0 adds the `codex_fanout` condition: alert when the descendants of `codex.exe` exceed 150 or their `node` private bytes exceed 8 GB (two samples), naming the counts, the limits and the remedy (archive idle Codex threads, each of which holds its own stdio MCP set). Kill switch `MEMORY_GUARD_CODEX_FANOUT_ENABLED=false`; it touches no process. See `docs/adr/memory_guard_adr.md` (addendum 2026-12-16).
- Fix: `tools/node-retention` 0.16.1 keeps a tree whose entry vanishes while it is read as in use instead of failing `shm-gc` and the guard, keeps any other unreadable tree on its own while the run goes on, and gives each thread of a zombie leader its own retry bound, so thread churn no longer fails the process scan, adds a real-kernel `pthread_exit` regression test, and records the on-node probe output and the unshared `CLONE_FILES`/`CLONE_FS` limitation. See `docs/adr/node_disk_retention_adr.md`, "Zombie thread-group leaders".
- Add the LiteLLM LM Studio wiring: the `litellm` service gets `LMSTUDIO_DELTA_FLYER_API_BASE` (required, no default) and the token as the Swarm secret `litellm_lmstudio_delta_flyer_api_key`, fetched at deploy time from trust-agent federated custody (entity `cluster-litellm`). The entrypoint exits 78 when the token is empty or missing or the base is not `https://.../v1`, so the model can never fall back to the default OpenAI endpoint. See `docs/adr/litellm_lmstudio_delta_flyer_adr.md`. Rollback: redeploy the previous `llms-governance` litellm spec.
- Fix: `apps-dist_web` (internal app-distribution origin) uses `restart_policy.condition: any` (delay 5s, 10 attempts per 300 s) so a clean exit no longer leaves it at 0/1 with a 502 on the public route; its task had exited 0 about four hours before 2026-12-23. Image, placement, volume and health check are unchanged. See `docs/adr/zero_replica_service_recovery_adr.md`, addendum 2026-12-23. Rollback: revert and redeploy `apps-dist`.
- Activate the Image Review blob cutover: `stacks/apps/image-review.yml` defaults `IMAGE_REVIEW_BLOB_STORE` to `s3` (RustFS bucket `image-review`) and sets `IMAGE_REVIEW_S3_READ_THROUGH_POSTGRES=true` so objects that still live in PostgreSQL stay readable; no PostgreSQL blob is deleted. Gates: service 0.8.0 deployed, 749/749 objects sha256-verified, RustFS volume in the verified restic backup. Rollback: `IMAGE_REVIEW_BLOB_STORE_MODE=postgres` and redeploy. See `docs/adr/s3_object_store_adr.md` in minecraft-render-review.
- Add Prometheus group `node-block-io-pressure`: recording rules `node:io_psi_some_pct:rate1m`, `container:fs_writes_bytes:rate2m` and `container:fs_reads_bytes:rate2m`, and alert `NodeBlockIoPressureHigh` (I/O PSI some above 40 % for 3 min, warning) whose annotation names the top container writers and readers from the deployed cAdvisor, with promtool tests. The 2026-12-22 build-node saturation (about ten services restarted by healthcheck timeouts) had no alert inside the event and no named writer; cAdvisor already scraped every node, but its task on the build node was replaced during the event. See `docs/adr/node_block_io_pressure_alert_adr.md`.
- Fix: `tools/node-retention` 0.16.0 reclaims the regenerable subtrees (`.venv`, `node_modules`, test scratch) of tmpfs trees that source custody keeps, collects `/dev/shm/<lane>-*` directories of finished lanes (and directories naming a dead pid) after 2 h and 1 h instead of 48 h, and adds the `HostSwapFreeBelowGateFloor` alert (`SwapFree` under 3 GiB for 10 minutes) with a promtool test. Cold tmpfs pages of finished lanes had filled swap to 611 MB free on 2026-12-22 and the CI job gate refused jobs. See `docs/adr/node_disk_retention_adr.md`, "Regenerable subtrees and finished-lane directories".
- Add the bucket egress guard: `main-monitoring` gains `gcp-egress-exporter` (the Prometheus community Stackdriver exporter reading Cloud Monitoring `network/sent_bytes_count` of one bucket, read-only, deployed paused at zero replicas until its credential exists), the Prometheus job, the alerts `GcpBucketEgressDailyHigh` (20 GiB in 24 h), `GcpBucketEgressBurst` (10 GiB in 1 h), `GcpEgressExporterDown`, `GcpEgressExporterScrapeFailing`, `GcpEgressExporterScrapeStale` and `GcpEgressMetricAbsent`, and promtool unit tests. See `docs/adr/gcp_egress_guard_adr.md`.
- Add the append-only media backup: `main-backup` gains `media-restic-server` (`rclone serve restic --append-only`, Coldline objects) and `media-backup` (monthly restic snapshot of `/srv/media`, monthly metadata check, quarterly one-file restore with checksum), a separate repository `backups/frost-fang/media` with two keys, the Prometheus alerts `NodeMediaBackupFailed`, `NodeMediaBackupStale` and `NodeMediaBackupMetricsMissing`, and tests. Cost about 2.2 USD a month. See `docs/adr/node_media_restic_backup_adr.md`.
- Fix: the Gatus probes now follow the client path and can fail. `scripts/gatus_probes.py` generates one probe per Traefik router hostname (https with `[CERTIFICATE_EXPIRATION] > 72h`, `tls://` handshake for the SNI-routed TCP routes), replacing a single check that always passed (`[STATUS] == 0` is also a failed connect, and it dialled `POSTGRES_INTERNAL_PORT` instead of Traefik's `INTERNAL_PORT`). The internal Postgres path is a secondary diagnostic, a test fails when a router hostname has no probe, and Gatus is pinned off ephemeral nodes. See `docs/adr/gatus_checks_must_fail_adr.md`.
- `tools/node-retention` 0.15.0 reclaims `build` and `.dart_tool` of idle Flutter projects in CI job dirs without Git, keeping APK/AAB, with a manifest and the plan in the journal. See `docs/adr/node_disk_retention_adr.md`, "Build output in non-git job dirs".
- Fix (safety): `tools/node-retention` 0.14.4 reads the live threads of a process whose main thread exited (the leader reads `Z` and holds nothing itself), so a tree held only by a surviving thread is no longer treated as unused; an unreadable `/proc/<pid>/task` fails closed. See `docs/adr/node_disk_retention_adr.md`, "Zombie thread-group leaders".
- Fix: `tools/node-retention` 0.14.3 identifies a process by its start time only, so a kernel thread changing scheduler state during the `/proc` scan no longer fails tmpfs collection and the guard; a process that exits during the scan is tolerated, and a reused pid or an exit in progress is read again up to 3 times before the scan fails closed. See `docs/adr/node_disk_retention_adr.md`, "Process scan races".
- Fix: `tools/node-retention` 0.14.2 raises `MountScanError` for a container listing that fails, times out or cannot start (0.14.1 let the raw subprocess errors through), inspects with `--type container`, and states exactly which failures fail the mount scan closed. See `docs/adr/node_disk_retention_adr.md`, "Container mount scan races".
- Fix: `tools/node-retention` 0.14.1 tolerates a container removed during the mount scan (only "no such object/container" for an id it asked about) instead of failing the whole run, re-inspects the rest and re-lists until stable; every other daemon error still fails closed. See `docs/adr/node_disk_retention_adr.md`, "Container mount scan races".
- Fix: `tools/node-retention` 0.14.0 stops its own source custody reads (work-tree hashing, git reading `.git` directories and files and `.gitignore`) from counting as a use of a tmpfs tree, which kept idle job trees and stray directories "used 0.0 h ago" indefinitely; runs also print grouped skip reasons. See `docs/adr/node_disk_retention_adr.md`, "Idle time ignores the collector's own reads".
- Add the manager build refusal: `tools/manager-admission-guard` 0.3.1 `authz` is a Docker authorization plugin on the Swarm manager that refuses image builds (`/build`, `/session`, `/grpc`, buildx builder containers) and names the build node, loaded with a `daemon.json` reload and live on the manager since 2026-12-08 16:26 UTC (0.3.0 read the documented `RequestURI` instead of the wire `RequestUri` and denied every Engine call for about 11 s before rollback); the guard refuses `buildx_buildkit_*` containers; the daily builder prune keeps the Engine endpoint with `DOCKER_BUILDKIT=0`. See `docs/adr/manager_build_refusal_adr.md`.
- Fix: `uv.lock` records the nested `cluster-utils` at 0.6.0, whose `deploy build-service` builds on the build node by default.
- Fix: `uv.lock` records the nested `cluster-utils` at 0.5.0 with its `pydantic-settings` dependency. The manager's `cluster-utils` checkout follows its committed `master` again, and with the 0.3.0 lock entry `uv run` either rewrote the lock or ran without `pydantic-settings` (`keycloak public-client` failed with ModuleNotFoundError).
- Add Prometheus group `postgres-statement-load`: recording rule `pg:statement_seconds:rate30m` and alert `PostgreSQLStatementHot` (one statement above 0.1 backend-seconds per second for 30 min, warning), after one recurring bus query held about 75 % of the shared PostgreSQL's statement time on 2026-12-08. See `docs/adr/postgres_hot_statement_alert_adr.md`.
- Raise the repository Python floor to 3.12 (`requires-python = ">=3.12"`, `uv.lock` re-resolved) and pin 3.13 in `.python-version`; the CI helper scripts `scripts/check_private_indicators.py`, `scripts/env_contract.py` and `scripts/secret_scan_guard.py` declare `>=3.12` as well. Stacks with their own interpreter pins (notebooks bootstrap, `stacks/llms/agents.yml`) are separate follow-ups. The change was found uncommitted in the manager checkout on 2026-12-08 and moved here so the checkout can follow `origin/main`.
- Change: `tools/drive-health` 0.3.0, the `drive-health` dashboard and the `Drive health` alerts are in plain English, and every sentence comes from one module (`wording.py`), published to consumers through `drive_health_text_info`. States are Replace now, Replace soon, Keep an eye on it, Healthy and No data, each with an action that says whether to buy, watch or turn off. The hand-filled `ratings.toml` and the `drive_health_rated_*` series are removed. Two new tests fail on host, model or serial literals in presentation code and on copied wording in the dashboard or alerts. See `docs/adr/drive_health_monitoring_adr.md`.
- Change: `tools/drive-health` 0.2.0, the `drive-health` dashboard and the `Drive health` alerts speak plain Spanish: each disk says Cambiar ya, Cambiar pronto, Vigilar, Bien or Sin dato, why (with the number and what normal is), what to do, whether it gets worse in 7 days, and which disk it is (host, letters or mount points, model, size, type). New series `drive_health_verdict`, `drive_health_finding`, `drive_health_defects`, `drive_health_location_success`; `drive_health_issue` removed, `drive_health_status` deprecated. See `docs/adr/drive_health_monitoring_adr.md`.
- Add `tools/manager-admission-guard` 0.2.0, the `user.slice` CPU/IO weight 20 drop-in and alert `ManagerCpuPressureSaturated`: ad-hoc containers on the Swarm manager are refused (test-job names, over budget, under pressure) or capped at CPU shares 128, 1 CPU and 1 GiB without swap, after agent jobs drove the manager to 99 % CPU PSI and a healthcheck restart loop on 2026-12-08. See `docs/adr/manager_admission_guard_adr.md`.
- Fix: `tools/drive-health` 0.1.1 reports Windows disk I/O time in seconds; 0.1.0 divided psutil's seconds by 1000, so gabriel-pc latency read 1000 times too low. See `docs/adr/drive_health_monitoring_adr.md`.
- Add `tools/drive-health` 0.1.0, the Grafana dashboard `drive-health` and the alert group `Drive health`: SMART health, wear, error growth and latency against each drive's own baseline for every physical drive. See `docs/adr/drive_health_monitoring_adr.md`.
- Scope Android signing key custody to create and read in OpenBao. See docs/adr/openbao_android_signing_custody_adr.md.
- Add Swarm replica alerts for sustained deficits, incomplete replica counts, and unavailable telemetry. Roll out the new Prometheus rules under their own config revision. See `docs/adr/swarm_replica_deficit_monitoring_adr.md`.
- Fix: let the decision inbox API, Japan trip assistant, and Japan trip MCP refill their slots after a clean exit using a bounded restart policy. See docs/adr/zero_replica_service_recovery_adr.md.
- Add Prometheus group `build-node-cpu-pressure`: recording rules `node:cpu_psi_some_pct:rate1m` (one series per node) and `node:cpu_psi_some_pct:p95_60m`, and alert `BuildNodeCpuPressureHigh` (frost-fang, CPU PSI some above 25 % for 5 min, warning). Loaded through `prometheus_rules` with a config bump. See `docs/adr/build_node_cpu_pressure_alert_adr.md`.
- Fix: six services that were paused at 0 in the live Swarm while the source said 1 (`kong`, `hermes`, `honcho`, `honcho-deriver`, `service-autoheal`, `kuma`) declare `replicas: 0` explicitly, so a stack deploy no longer reactivates them. A pause, not a retirement; live-only `shepherd` and `dokploy` are untouched. See `docs/adr/paused_services_default_disabled_adr.md`.
- Fix: `apps-japan-trip-backend_backend` uses `restart_policy.condition: any` (delay 5s, 10 attempts per 300 s) so a clean exit no longer leaves it at 0/1; recovered 2026-12-02 through `cluster-utils deploy service` with the unchanged digest. See `docs/adr/zero_replica_service_recovery_adr.md`.
- Fix: `disk-cleanup` runs `configs/maintenance/image-retention.sh`. Hourly it tags service-spec and previous-spec digests (managers) and the newest 3 digests per repository as `retained-*`, so no prune deletes images pulled by digest only. Daily it releases old stale tags and runs the same Docker prunes. Rolling out a change to the script needs `--bump-config`. See `docs/adr/deploy_source_binding_and_image_retention_adr.md`.
- `cluster-utils` 0.3.0 (nested repository): `deploy service` and `deploy stack` stop before any `.env` or Swarm change unless the compose file and every local file it reads are byte-identical to a freshly fetched `origin/main`. The only bypass is `--allow-unreviewed-source "<reason>"`. Same ADR.
- Fix: restore four services left at 0/1. MinIO moves to the digest-pinned Chainguard build of the community source (`cgr.dev/chainguard/minio`, run as root for the existing volume) because the upstream images were withdrawn; Firecrawl Playwright (live shape persisted, digest pinned) and the Firefly upload backup use `restart_policy.condition: any` with a 300 s window so a node loss or exit 0 refills the slot. See `docs/adr/zero_replica_service_recovery_adr.md`.
- `tools/node-retention` 0.7.1: reinstall the tool environment with copies to remove its dependency on shared uv-cache entries. See `docs/adr/node_disk_retention_adr.md`.
- Lower the `llms-governance_open-webui` memory limit from 8G to 3G and add a 768M reservation (7-day peak 644 MB resident, 1,245 MB with swap). No swap setting is added; the benefit is small because the swapped pages are cold. See `docs/adr/open_webui_memory_limit_adr.md`.
- Fix: `vault-sync` stops its cycle at the first HTTP 401/402/403/429 from the model backend instead of repeating the failing call for every vault file. With `DRY_RUN=true` the manifest never advances, so every file was re-extracted each cycle: about 8,000 `gpt-5-mini` calls a day answered 429 "no credits remaining" through LiteLLM since 2026-11-10. Extraction resumes by itself when credits return.
- Raise the default of `LITELLM_COMMIT_GUARD_FLOOR_GIB` from 6 to 11 GiB: a cold Ollama load adds about 10 GB of commit, so a 6 GiB floor admitted loads that could exhaust the host (minimum headroom 1.1 GiB observed on 2026-11-27). Set the variable to 6 to roll back.
- Fix: the LiteLLM commit-headroom guard no longer uses `from __future__ import annotations`; LiteLLM loads callbacks without a `sys.modules` entry and the dataclass crashed proxy startup. The test now loads the hook the same way.
- Add the LiteLLM commit-headroom guard (`stacks/llms/configs/litellm/commit_headroom_guard.py`), dark behind the per-key flag `LITELLM_COMMIT_GUARD_KEY_ALIASES`: a cold load on the gabriel-pc Ollama gets HTTP 503 with `Retry-After` and an explicit reason when Windows free virtual memory is under `LITELLM_COMMIT_GUARD_FLOOR_GIB` (default 6); missing, stale or malformed signal fails closed. `tools/memory-guard` 0.4.0 adds `publish-headroom` (flag `MEMORY_GUARD_HEADROOM_PUBLISH_ENABLED`), which writes the headroom into the gabriel-pc-wsl node-exporter textfile collector every minute without starting WSL. See `docs/adr/litellm_commit_headroom_guard_adr.md`.
- Set `OLLAMA_KEEP_ALIVE=45s` on `llms-governance_ollama` (default was 5 minutes) so the GPU model unloads sooner after a chat burst and the WSL VM gives its commit back; `OLLAMA_CONTEXT_LENGTH=128000` is unchanged (`docs/adr/ollama_keep_alive_45s_adr.md`).
- `tools/node-retention` 0.7.0: sweep dead pytest scratch runs (`run-<pid>-<random>`) on fixed-size scratch volumes such as frost-fang's `/ps`: a dead pid goes after 2 h idle, and above a 4 GiB cap the oldest dead ones after 15 min idle; live pids, symlinks and other names are never touched. See `docs/adr/node_disk_retention_adr.md`.
- `tools/memory-guard` 0.1.1: a failed alert attempt counts toward the rate limit; the run still exits 1.
- Add `tools/memory-guard` 0.1.0: read-only Windows memory-pressure watchdog (commit limit, free RAM, non-paged pool, top 10 processes by private bytes) that alerts through agent-bridge after two low samples, one alert per condition per 30 minutes, with a recovery message. Task Scheduler launcher every 5 minutes at BelowNormal. See `docs/adr/memory_guard_adr.md`.
- Add `tools/open-prs-feed` 0.1.0: writes the open pull request list (`open-prs.json`) that node-retention 0.6.0 reads to release job directories of merged or closed PRs, plus a detail file with head SHA, branch and update time. Fails closed and keeps the last good file on any source failure, malformed row, truncated page or empty answer. See `docs/adr/open_prs_feed_adr.md`.
- Fix: add reviewed host rsyslog source using `maxsize 5G` so the daily and weekly schedules remain effective. Node-retention 0.3.1 adds native debug regression checks using its existing Python 3.13 pin. Activation remains separate and requires preservation of diagnostic history; see `docs/adr/rsyslog_retention_schedule_adr.md`.

- Fix: make the legacy rclone repair claim atomic across Linux coreutils variants and keep the existing repair pathname. The Rust service keeps its current execution path. See `docs/adr/rclone_fixer_rust_rollout_adr.md`.

## 0.3.0

- Add to `tools/node-retention` 0.3.0: a `protected_image_refs` setting (reference to expected image id, JSON in `NODE_RETENTION_PROTECTED_IMAGE_REFS`, empty by default) that guards a CI helper image that jobs run with `--pull=never`. Before any image prune, `plan` and `apply` check every protected reference; a missing reference or another id refuses the prune, makes `plan` and `apply` exit 1 with the reference, expected id and observed id, and marks the run failed in the manifest, ledger row and metrics. A new `verify-images` command applies the same rule for scripts that prune on their own. The Docker adapter refuses any prune subcommand with `-a` in any spelling, `--all` or `--volumes`. Expected ids are validated as `sha256:<64 hex>` and an image lookup that fails, times out, finds no docker binary or answers empty aborts the run and leaves a failed ledger row. See `docs/adr/node_disk_retention_adr.md`.

## 0.2.0

- Add `main/feature-flags`: the cluster feature-flag service (Unleash OSS 8.3.1 pinned by digest, two replicas on two stable nodes, database through `cluster-utils db create-service-db`, covered by the existing `postgres-backup` job), its admin panel behind Keycloak through the shared oauth2-proxy, a token-only API route for SDKs and break-glass, and a same-origin frontend route for applications. See `docs/adr/feature_flags_service_adr.md`.
- Add: Prometheus job `feature-flags` with `FeatureFlagServiceDown` and `FeatureFlagServiceDegraded` (promtool tests), the Grafana "Errors by feature flag" dashboard and `FeatureFlagRaisesErrorRate` alert definitions, and the `tools/flags-breakglass` uv package (admin API with read-back, database fallback when the service is down).
- Add (independent review): `flags-breakglass` 0.2.0 has `--dry-run` on `kill` and `enable`, and treats a rejected token (HTTP 401/403) as an explicit failure instead of falling back to the database behind a running service. The ADR states the AGPL-3.0 private-use position and records the review's live checks (replica kill, stop-first rolling update, per-user frontend evaluation, log scan) and open findings.

## 0.1.9

- Add `tools/node-retention` 0.2.0, the standing disk retention policy for the build worker: plan (dry run), apply and guard commands, manifest before every deletion, ledger rows `who=retention`, textfile metrics and two systemd user timers. Deletion is fail-closed: an unreadable job ledger stops the run, paths of running ledger jobs, trees with a mount point or a Unix socket, symlinked ancestors and roots under system or Docker trees are never deleted, and safety is re-checked just before each delete. See `docs/adr/node_disk_retention_adr.md`.
- Prometheus: `NodeRootFreeBelowRetentionFloor`, `NodeRetentionStale`, `NodeRetentionRunFailed` and `MinecraftServerMemoryNear16G` alerts with rule tests. See `docs/adr/minecraft_memory_budget_adr.md`.
- CI: the node-retention test suite runs in the pre-commit workflow.

## 0.1.8

- Fix `main/traefik`: the `HOMELAB_PRIVATE_DIR` required-variable messages contained hyphens, which `docker stack deploy` reads as the default operator, so the Prometheus ingress probe targets and five Grafana dashboards resolved to a wrong path and the services could not be redeployed. Messages are hyphen-free and guarded by a test. See `docs/adr/swarm_interpolation_required_message_adr.md`.

## 0.1.7

- Docs: the HDD-backed node record now covers memory. Job scratch moved to tmpfs became swap-out; adds the admission signal, the per-job footprint, the node budget and the runtime zswap change. No stack configuration changes.

## 0.1.6

- ClickHouse: pin the exact running release by digest and remove the self-telemetry tables (`trace_log`, `text_log`, `metric_log`, `asynchronous_metric_log`, `part_log` and related) that wrote to the data disk around the clock; `query_log` and `crash_log` stay. Existing tables are kept.
- Prometheus: `HostIoPressureSustained` and `HostDiskSaturated` alerts with rule tests.
- Docs: troubleshooting note for throwaway test databases. See `docs/adr/hdd_node_io_budget_adr.md`.

## 0.1.5

- Static journey nginx: compress text assets with gzip and serve a static `/reset` recovery page with `Cache-Control: no-store`. The versioned config name changes with `JOURNEY_VERSION`, so the next rollout of the stack picks it up.

## 0.1.4

- Stagger the start of the GPU and AI services on the ephemeral GPU node after a VM start: an uptime-slot startup gate in the entrypoint of whisper, ollama, jellyfin, jellyseerr, sonarr, radarr, bazarr, qbittorrent, jupyter-tensorflow and comfy-gpu, ordered restart delays, memory reservations and a longer whisper start period. `vllm-gemma4` stays at zero replicas. See `docs/adr/gpu_node_staggered_start_adr.md`.

## 0.1.3

- Pin Traefik to the previously deployed immutable digest so a routing-only service update cannot silently upgrade the proxy through the floating `latest` tag.

## 0.1.2

- Resolve the exact OpenBao and Keycloak TLS hostnames to Traefik's existing `trust-internal` endpoint for Trust Agent consumers. This preserves TLS/SNI and network segmentation while avoiding an unreachable container-to-local-Tailscale hairpin.

## 0.1.1

- Refresh vulnerable Python dependency locks within the existing declared constraints, including AnyIO 4.14.2, LiteLLM 1.88.6, aiohttp 3.14.3, urllib3 2.8.0, Mako 1.4.2, multidict 6.9.1, and patched HTTP, parsing, and serialization dependencies.
- Preserve the existing cryptography 46, virtualenv 20, langsmith 0.6, and langgraph-sdk 0.3 compatibility lines. Advisories requiring incompatible upgrades remain open for a separately validated migration.
- Keep the editable cluster-utils source declaration unchanged. No stack configuration, deployment, service state, or credentials are changed.
