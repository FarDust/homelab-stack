# Changelog

## Unreleased

- Fix: the Gatus `Postgres TCP` check always passed (`[STATUS] == 0` is also what a failed connect returns, and it timed out at 10 s against the SNI-routed ingress name). All Gatus checks now require `[CONNECTED] == true`, a response-time bound and a 5 s timeout, and `Postgres TCP` connects to the Swarm service; `tests/test_gatus_config.py` guards it. See `docs/adr/gatus_checks_must_fail_adr.md`.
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
