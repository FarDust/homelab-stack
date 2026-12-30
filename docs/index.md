# Cluster documentation

## Monitoring and logging

- [Supabase analytics stays on a stable node](adr/stable_node_analytics_adr.md)
- [Minecraft keeps a higher CPU weight than test containers](adr/minecraft_cpu_weight_adr.md)
- [Neo4j starts as its own user](adr/neo4j_non_root_start_adr.md)
- [Traefik OAuth query credential redaction](adr/traefik_oauth_log_redaction_adr.md): sanitize access telemetry before persistent queues and Loki ingestion.

## Speech and model serving

- [Managed desktop tunnel health](adr/desktop_tunnel_health_adr.md): external backend readiness, stable IPv4 probing and local connector diagnostics.
- [Blackbox Exporter placement and zero-replica escalation](adr/blackbox_exporter_placement_adr.md): why the exporter stayed 0/1 for 13 h (ephemeral node, empty image cache, exhausted restart policy), the placement and restart fix, and the `SwarmServiceNoRunningReplicas` alert
- [Recovery of services left at 0/1](adr/zero_replica_service_recovery_adr.md): why MinIO, MLflow, Firecrawl Playwright and the Firefly upload backup stayed at 0/1, the Chainguard MinIO image, `condition: any` restart policies and the recovery runbook (tests in `tests/test_zero_replica_service_recovery.py`).
- [Health check tolerance](adr/health_check_tolerance_adr.md): why Firefly, the Olympus bridge, the Ollama text fallback and the Pterodactyl panel need ten failed checks before Swarm replaces them (tests in `tests/test_health_check_tolerance.py`).
- [Cluster feature-flag service](adr/feature_flags_service_adr.md): Unleash OSS as stack `main-feature-flags` (two replicas, Keycloak through oauth2-proxy on the panel, token route for SDKs and break-glass, same-origin frontend route), what "never fails" means, live failure tests, the `tools/flags-breakglass` CLI, Prometheus alerts and the Grafana "Errors by feature flag" dashboard (tests in `tests/test_feature_flags_service.py`, `tests/prometheus/feature-flags-alerts.test.yml`, `tools/flags-breakglass/tests`).
- [LiteLLM local text-only fallback](adr/litellm_local_text_fallback_adr.md): local Gemma 3 4B as the last hop of text-only aliases, the no-tools rule, node-local weights (no GCS egress), placement, rollback (tests in `tests/test_litellm_local_text_fallback.py`).
- [LiteLLM commit-headroom guard](adr/litellm_commit_headroom_guard_adr.md): pre-call hook that answers 503 + Retry-After instead of a cold Ollama load on gabriel-pc when Windows free virtual memory is below the floor (default 6 GiB), signal from memory-guard via the node-exporter textfile collector, per-key flag `LITELLM_COMMIT_GUARD_KEY_ALIASES`, [runbook](runbooks/litellm-commit-headroom-guard.md) (tests in `tests/test_litellm_commit_headroom_guard.py`).
- [Vault-sync backend refusal](adr/vault_sync_backend_refusal_adr.md): vault-sync ends its cycle on HTTP 401/402/403/429 from the model backend instead of retrying every file (8,000 429s a day while OpenAI credits were exhausted); tests in tests/test_vault_sync_backend_refusal.py.
- [LiteLLM commit-headroom guard](adr/litellm_commit_headroom_guard_adr.md): pre-call hook that answers 503 + Retry-After instead of a cold Ollama load on gabriel-pc when Windows free virtual memory is below the floor (default 11 GiB), signal from memory-guard via the node-exporter textfile collector, per-key flag `LITELLM_COMMIT_GUARD_KEY_ALIASES`, [runbook](runbooks/litellm-commit-headroom-guard.md) (tests in `tests/test_litellm_commit_headroom_guard.py`).
- [Low-end Ollama CPU budget](adr/ollama_low_end_cpu_budget_adr.md): the 2026-11-13 CPU saturation of the GPU worker, the alert-formatter caller, the CPU limit and the `HostCpuPressureSustained` alert (config in `stacks/llms/governance.yml`, rule in `stacks/main/configs/prometheus/alert.rules`).
- [vLLM Gemma on demand](adr/vllm_gemma4_read_routes_adr.md): a static `/v1/models` list, reads that never wake the scale-to-zero engine, and a readiness healthcheck that fits the Sablier window; every other method, inference included, can start a Sablier session (tests in `tests/test_vllm_gemma4_read_routes.py`).
- [STT runtime and credential decision](adr/cluster_stt_adr.md): official serving runtime, LiteLLM alias, exact-path custody, acceptance gates and rollback.
- [Proposed on-demand STT and Chilean dictation benchmark](adr/stt_sablier_chilean_benchmark_adr.md): compare bilingual accuracy and first-request latency before moving speech recognition to Sablier.

## App distribution

- [Inpainter data API deployment](adr/inpainter_data_stack_adr.md)
- [Inpainter Web sync connection policy](adr/inpainter_web_sync_csp_adr.md)
- [Image Review owner publication runtime](adr/image_review_owner_runtime_adr.md)

- [Internal app-distribution origin](adr/app_distribution_internal_adr.md): circle 0 origin of the distribution circles, a signed F-Droid-style repository on a read-only host with Range/ETag and an add-only WebDAV publish host, rollback by republishing, no deletion by the publisher, index-key custody (tests in `tests/test_apps_dist_stack.py`).

## Placement and operations

- [Decision Inbox migration-safe rollback](adr/decision_inbox_migration_rollback_adr.md): preserve an additive schema and the verified previous startup command across a schema-changing release.

- [Swarm replica deficit monitoring](adr/swarm_replica_deficit_monitoring_adr.md): single-manager replica metrics, alert behavior and recovery checks.
- [Manager admission guard](adr/manager_admission_guard_adr.md): login-slice CPU weight, ad-hoc container admission and caps on the Swarm manager, and the manager saturation alert ([tool](https://github.com/FarDust/homelab-stack/blob/main/tools/manager-admission-guard/README.md)).
- [Manager build refusal](adr/manager_build_refusal_adr.md): Docker authorization plugin that refuses image builds on the Swarm manager and points to the build node ([tool](https://github.com/FarDust/homelab-stack/blob/main/tools/manager-admission-guard/README.md)).

- [Paused services deploy at zero replicas until a deliberate re-enable](adr/paused_services_default_disabled_adr.md)
- [Deploy source binding and image retention](adr/deploy_source_binding_and_image_retention_adr.md): `cluster-utils deploy` stops unless the deployed files equal `origin/main` (break-glass needs a reason), and `disk-cleanup` tags service-spec and newest digests so no prune deletes pinned images (tests in `tests/test_image_retention_script.py`; the gate's tests live in the nested cluster-utils repository).
- [Add a worker node](runbooks/add-a-worker-node.md): host setup, network check, rclone plugin, join, labels and verification.
- [Node labels](node-labels.md): approved placement groups.
- [GPU monitoring](gpu-monitoring.md): GPU observations.
- [Naming standards](naming-standards.md): cluster naming conventions.
- [Messaging](messaging.md): messaging services.

## Automation

- [n8n Gmail alert intake](adr/n8n_gmail_alert_intake_adr.md): read-only Gmail polling (`gmail.readonly` through the generic Google OAuth2 credential), sanitized structured events, dedupe, pull feed and ack for the team poller, deployed inactive ([runbook](runbooks/n8n-gmail-alert-intake.md); tests in `tests/test_n8n_gmail_alert_intake.py`).

## Data backups

- [Encrypted off-host backup of node-local volumes](adr/node_volume_restic_backup_adr.md): restic snapshots of the storage node's volumes and MongoDB and ClickHouse logical dumps to GCS (`stacks/main/backup.yml`), trust-agent key custody plus an independent recovery key, weekly restore checks and the `NodeVolumeBackup*` alerts.
- [Append-only encrypted backup of the media disk to Coldline](adr/node_media_restic_backup_adr.md): restic over an append-only `rclone serve restic` server writing Coldline objects for `/srv/media` (`stacks/main/backup.yml`), monthly snapshot and metadata check, quarterly one-file restore, two keys, `NodeMediaBackup*` alerts.

- [openGym data](adr/opengym_stack_adr.md): Keycloak sign-in, guarded file storage as a temporary exception with copies to RustFS, the move between nodes and the PostgreSQL fix that ends the exception ([runbook](runbooks/opengym.md), [keeper](https://github.com/FarDust/homelab-stack/blob/main/tools/opengym-keeper/README.md), [operations tool](https://github.com/FarDust/homelab-stack/blob/main/tools/opengym-ops/README.md); tests in `tests/test_opengym_stack.py`, `tests/prometheus/opengym-alerts.test.yml`).

## Game server backups

- [Pterodactyl GCS backup proposal](adr/pterodactyl_gcs_backup_proposal_adr.md): proposed identity, staging, restore verification and rollback gates.
- [Wings game-container host prerequisites](adr/wings_container_host_prerequisites_adr.md): machine-id bind source and container DNS for game servers.

## Capacity and scheduling decisions

- [Correlated CI pressure admission](adr/ci_admission_correlated_pressure_adr.md): coherent swap and I/O observation, explicit unknown outcomes, provisioning and aggregate-reservation limitation.

- [CI admission tmpfs budget](adr/ci_admission_tmpfs_budget_adr.md): account for growth after pre-staging and fail explicitly when tmpfs usage cannot be read.
- [Bounded CI job reporting](adr/ci_job_report_budget_adr.md): one indexed process snapshot, original-job report deadline, explicit partial/unknown outcomes, canonical publisher boundary and immutable host-config adoption.
- [Rsyslog retention schedule](adr/rsyslog_retention_schedule_adr.md): restore daily/weekly rotation alongside the 5 GiB size limit, native debug regression checks, diagnostic preservation and activation/rollback requirements; source candidate only.
- [Memory and swap budgeting](adr/2026-10-11-memory-swap-budgeting.md): every memory budget states its swap budget.
- [Node-local state pinning](adr/node_local_state_pinning_adr.md): which volumes are node-local and how consumers are pinned.
- [Roaming node placement](adr/roaming_node_placement_adr.md): which services stay off a roaming node (tests in `tests/test_roaming_node_placement.py`).
- [Ephemeral rebalance Rust rollout](adr/ephemeral_rebalance_rust_rollout_adr.md): controller rollout and gates.
- [rclone cache disk budget](adr/rclone_cache_disk_budget_adr.md): size caps and one free-space floor for every rclone volume of the GPU node, and the check for limits the plugin never applied (`scripts/rclone_volume_limits.py`, tests in `tests/test_rclone_cache_budget.py`).
- [rclone-fixer cache scan budget](adr/rclone_fixer_cache_scan_budget_adr.md): the per-cycle VFS cache walk never finished and thrashed the controller's 64M cgroup and the root disk; scan bounded to one entry, memory budget unchanged (tests in `tests/test_rclone_fixer_scan_budget.py`).
- [Ollama keep-alive of 45 seconds](adr/ollama_keep_alive_45s_adr.md): why the high-end Ollama unloads its model 45 s after the last request, the commit-headroom measurements behind it and the rollback (config in `stacks/llms/governance.yml`).
- [Open WebUI memory limit](adr/open_webui_memory_limit_adr.md): why Open WebUI is limited to 3 GiB with a 768 MiB reservation, the 7-day measurements, the swap statement and the rollback (config in `stacks/llms/governance.yml`).
- [llama.cpp Qwen4 35B-A3B abliterated service](adr/llamacpp_qwen4_abliterated_adr.md): official llama.cpp CUDA server on the RTX 5090 node, scale-to-zero through Sablier, GGUF weights on the node's own disk, direct OpenAI-compatible route for OpenChamber (tests in `tests/test_llamacpp_qwen4.py`).
- [LiteLLM route to LM Studio on delta-flyer](adr/litellm_lmstudio_delta_flyer_adr.md): `qwen4-35b-a3b-lmstudio` model entry endpoint from the environment, token as a Swarm secret fetched from trust-agent federated custody, entrypoint fails closed when either is missing (tests in `tests/test_litellm_lmstudio_delta_flyer.py`).
- [ComfyUI local model storage](adr/comfyui_local_model_storage_adr.md): optional node-local read-only checkpoints alongside the existing shared store, model selection and rollback.
- [ComfyUI input durability](adr/comfyui_input_durability_adr.md): node-local persistent upload references across task replacement, private storage scope and rollout.
- [ComfyUI private CPU region worker](adr/comfyui_private_cpu_region_worker_adr.md): dark-by-default Stage A inference, isolated network, local model custody and owner qualification.
- [ComfyUI idle model release](adr/comfyui_idle_release_adr.md): why ComfyUI unloads its models after 10 idle minutes, the commit measurements behind it and the whisper restart policy (tests in `tests/test_comfyui_idle_release.py`).
- [Staggered start of GPU and AI services](adr/gpu_node_staggered_start_adr.md): uptime-slot startup gate and ordered restart delays so the ephemeral node's services come up one at a time after a VM start (tests in `tests/test_gpu_node_staggered_start.py`).
- [One list of data that the file cleaners leave in place](adr/protected_data_list_adr.md): the owner's four groups, one file per node for every cleaner, and how old copies are listed for a decision.
- [Node disk retention policy](adr/node_disk_retention_adr.md): source custody for CI job dirs (owner notices), thresholds, protected set, the `tools/node-retention` planner and applier, timers, ledger row and textfile alert for a CI/build worker whose root filesystem fills with caches and job scratch; plus the measured state of dangling Docker volumes and a conservative rule for them.
- [Read-only namespace handle inspection](adr/node_namespace_handle_inspection_adr.md): inode-matched references, per-process-root mount views, trusted PID scope, partial evidence and native validation; separate from deletion authority.
- [Open PR feed for node-retention](adr/open_prs_feed_adr.md): `tools/open-prs-feed` writes the open pull request list that node-retention reads, fail-closed (any repository failure, malformed row or empty answer keeps the last good file), atomic over SSH from a host with an authenticated `gh`, every 15 minutes (tests in `tools/open-prs-feed/tests`).
- [Memory guard for the Windows desktop](adr/memory_guard_adr.md): `tools/memory-guard` is a Task Scheduler watchdog that touches no process (every 5 minutes, BelowNormal) that alerts through agent-bridge when free virtual memory is under 8 GiB or free RAM under 1 GiB in two samples, with the top 10 private-bytes processes and the non-paged pool (tests in `tools/memory-guard/tests`). Addendum 2026-11-25 (0.2.0): opt-in WSL page-cache drop under sustained pressure, 6 per hour, kill switch `MEMORY_GUARD_RECLAIM_ENABLED=false`, `.wslconfig` untouched. Addendum 2026-11-27 (0.5.0): `available RAM (free + standby)` label, kernel non-paged pool above 20 % of physical RAM as its own condition, page reads/s and `File` pool tag count in every alert (`unknown (<reason>)` when unreadable), one alert per state change plus a 6 hour reminder.
- [Bucket egress guard](adr/gcp_egress_guard_adr.md): Prometheus alerts on daily and hourly internet egress of one bucket from Cloud Monitoring (community Stackdriver exporter, read-only, deployed paused until its credential exists), why registry egress has no byte metric, activation steps and rollback (config in `stacks/main/monitoring.yml`, rules in `stacks/main/configs/prometheus/alert.rules`, tests in `tests/prometheus/gcp-egress-alerts.test.yml` and `tests/test_gcp_egress_guard.py`).
- [Node memory probe](adr/node_memory_probe_adr.md): read-only system unit that attributes swap to process and memory region (Java heap, metaspace, code cache, stacks, libraries) and publishes kernel reclaim rates and trigger snapshots; `tools/node-memory-probe`.
- [Game server memory budget](adr/minecraft_memory_budget_adr.md): no hard cgroup limit, JVM-bounded heap and non-heap memory under 16 GiB, the 15 GiB alert, and the zero-player restart procedure (the ServerStarter wrapper keeps the JVM flags until the container restarts).
- [Redis database IDs](redis-db-ids.md): per-service Redis database allocation.
- [Netdata parent image and memory budget](adr/netdata_parent_memory_budget_adr.md): parent metadata growth from container churn fixed by v2.12.2+, 6G limit with 4G reservation, implicit swap allowance, rollback (tests in `tests/test_netdata_parent_budget.py`).
- [The PostgreSQL exporter sends no broken query](adr/postgres_exporter_process_idle_adr.md): 0.18.1 instead of 0.18.0, and the test against a throwaway database
- [PostgreSQL hot-statement alert](adr/postgres_hot_statement_alert_adr.md): `PostgreSQLStatementHot` and the `pg:statement_seconds:rate30m` recording rule (one statement above 0.1 backend-seconds per second for 30 min on the shared PostgreSQL), loading by config bump and rollback (tests in `tests/prometheus/postgres-statement-load-alerts.test.yml`).
- [Build-node CPU pressure alert](adr/build_node_cpu_pressure_alert_adr.md): `BuildNodeCpuPressureHigh` and the `node:cpu_psi_some_pct` recording rules for frost-fang (PSI some above 25 % for 5 min, p95 acceptance 15 %), loading by config bump and rollback (tests in `tests/prometheus/build-node-cpu-pressure-alerts.test.yml`).
- [Node block-I/O pressure alert](adr/node_block_io_pressure_alert_adr.md): `NodeBlockIoPressureHigh` (I/O PSI some above 40 % for 3 min) whose annotation names the top container writers from the already-deployed cAdvisor, the `node:io_psi_some_pct:rate1m` and `container:fs_writes_bytes:rate2m` recording rules, and the 2026-12-22 build-node saturation evidence (tests in `tests/prometheus/node-block-io-pressure-alerts.test.yml`).
- [HDD-backed node I/O and memory budget](adr/hdd_node_io_budget_adr.md): what saturated a worker's hard disk, ClickHouse self-telemetry tables off with the image pinned, sustained I/O pressure and disk saturation alerts, operator decisions left open (tests in `tests/test_clickhouse_system_logs.py` and `tests/prometheus/io-pressure-alerts.test.yml`).

## Configuration and secrets

- [OpenBao opens itself after a restart](adr/openbao_auto_unseal_adr.md): the Trust Agent unsealer (`stacks/main/openbao-unsealer.yml`, off), compared with a static key, Cloud KMS and transit; migration, rollback, seal alerts and the rehearsal `scripts/openbao_seal_drill.py` (tests in `tests/test_openbao_seal.py`).
- [Android signing key custody policy](adr/openbao_android_signing_custody_adr.md): application-specific OpenBao permissions, effective policy verification and rollback.
- [TechDocs and Backstage catalog files](adr/techdocs_backstage_adr.md): `docs/index.md` as the published entry point, link rules and the strict build (tests in `tests/test_docs_site.py`).
- [Private deployment directory](homelab-private.md): `HOMELAB_PRIVATE_DIR`, the files each stack expects there, and the templates in `examples/homelab-private/`.
- [Required-variable messages in stack files](adr/swarm_interpolation_required_message_adr.md): `docker stack deploy` reads a hyphen in a `${VAR:?message}` as the default operator; messages stay hyphen-free, guarded by `tests/test_stack_interpolation_messages.py`.
- [PR-Agent CI review](adr/pr_agent_ci_adr.md): A2A review server behind LiteLLM, the `scripts/pr-agent-review.py` client, tailnet-only reachability and key renewal.
- [Cloudflare tunnel token as a file](adr/cloudflared_tunnel_token_secret_adr.md): the `cloudflared` service reads its token from a Swarm secret, never from the command line (tests in `tests/test_cloudflared_tunnel_token.py`).
- [Environment-variable contract](adr/env_contract_adr.md): typed contract in `config/env-contract.yaml`, `scripts/env_contract.py` (tests in `tests/test_env_contract.py`), the layered shell-script `.env`, and the secret-source recommendation (OpenBao via the Trust Agent, SOPS and Infisical compared).

## Observability and identity

- [Authenticated Marquez write route](adr/lineage_write_gate_adr.md): bearer-only oauth2-proxy gate for `POST /api/v1/lineage`, why its middleware lives on the `marquez` service, audience rule and rollback (tests in `tests/test_marquez_lineage_gate.py`).
- [Keycloak runs two instances](adr/keycloak_two_instances_adr.md): clustering, placement, health checks, what still stops login (database node, Swarm manager) and the database options
- [Keycloak database standby](adr/keycloak_db_standby_adr.md): streaming replication, cost, why promotion is manual, promotion and rebuild runbooks; rehearsal in `scripts/rehearse_postgres_standby.py`
- [Login alert that does not depend on Alertmanager](adr/identity_login_alert_adr.md): login probes, the Grafana group that reaches the broadcast channel, alert-delivery watch and the remaining external dead-man gap
- [Trust Agent operational flag mounts](adr/trust_operational_flag_mounts_adr.md): protected source-file variables, scoped Swarm mounts and rollback.
- [Trust Agent dependency routing](adr/trust_agent_dependency_routing_adr.md): exact TLS aliases on the existing isolated Traefik overlay avoid local Tailscale hairpin failures without widening service networks.
- [Traefik immutable image pin](adr/traefik_image_pin_adr.md): configuration-only deployments retain the reviewed proxy image digest.
- [Grafana managed ingress alert routing](adr/grafana_managed_ingress_alert_routing_adr.md): alert routing for managed ingress.
- [Node root filesystem alerts](adr/node_root_filesystem_alerts_adr.md): warning and critical free-space alerts for every node root filesystem and for the Docker data disk of the storage node (tests in `tests/grafana/test_docker_data_disk_rules.py`).
- [Physical drive health](adr/drive_health_monitoring_adr.md): `tools/drive-health` SMART textfile metrics, plain-language states from one wording source, their thresholds and sources, the `drive-health` dashboard and alert group, install and rollback (tests in `tools/drive-health/tests`).
- [Volcano Prometheus jobs disabled](adr/prometheus_volcano_targets_disabled_adr.md): retired Kubernetes scrape jobs commented out; deploy needs a `CONFIG_VERSION` bump.
- [Authelia backup direct discovery](adr/authelia_backup_direct_discovery_adr.md): how the backup finds its target.

## Further decision records

- [Authelia to Keycloak forwardAuth migration](adr/authelia_to_keycloak_forwardauth_adr.md)
- [ComfyUI rclone cache retention](adr/comfyui_cache_retention_adr.md)
- [Crash-loop sentinel rollout](adr/crash_loop_sentinel_rollout_adr.md)
- [Firefly III upload backup placement and Firefly pin](adr/firefly_upload_backup_placement_adr.md)
- [Gatus probes follow the client path and must be able to fail](adr/gatus_checks_must_fail_adr.md)
- [Grafana queries Loki directly on the overlay network](adr/grafana_loki_direct_datasource_adr.md)
- [Remove the Infinity vector database](adr/infinity_removal_adr.md)
- [Jackett stack definition](adr/jackett_stack_definition_adr.md)
- [Keycloak runs from a pre-built image with `start --optimized`](adr/keycloak_optimized_image_adr.md)
- [Keycloak is pinned to the storage-manager node](adr/keycloak_pinned_placement_adr.md)
- [Versioned LiteLLM upgrades](adr/litellm_versioned_upgrade_adr.md)
- [Loki log durability through scheduled GCS archives](adr/loki_gcs_durability_adr.md)
- [Loki stores chunks and index natively in GCS](adr/loki_gcs_native_storage_adr.md)
- [Loki primary store is local; GCS is a write-only backup; a second node holds a warm copy](adr/loki_local_primary_backup_adr.md)
- [Loki is pinned to the storage-manager nodes](adr/loki_pinned_placement_adr.md)
- [Loki sync concurrent transfer memory budget](adr/loki_sync_memory_budget_adr.md)
- [MLflow authentication through the mlflow-oidc-auth plugin](adr/mlflow_oidc_auth_adr.md)
- [Pooler orphan connections and role connection limits](adr/pooler_orphan_connection_limits_adr.md)
- [Portainer data on a local volume on the Swarm leader](adr/portainer_local_storage_adr.md)
- [Connection budget of the shared PostgreSQL](adr/postgres_connection_budget_adr.md): pool sizes, the connection alerts and the rule for a new client
- [Langfuse web listens on every network](adr/langfuse_web_bind_adr.md): the bind address behind the 502 answers and the pinned images
- [Pooled databases opt out of the server-wide idle session timeout](adr/postgres_pooled_idle_session_adr.md)
- [Pre-commit dotenv-linter without image builds](adr/pre_commit_dotenv_linter_prebuilt_adr.md)
- [Private indicator guard](adr/private_indicator_guard_adr.md)
- [Private static journey hosting](adr/private_static_journey_adr.md)
- [Scoped Rust recovery controller rollout](adr/rclone_fixer_rust_rollout_adr.md)
- [Qdrant API key loaded from its secret at start](adr/qdrant_api_key_from_secret_adr.md)
- [RustFS single-node storage](adr/rustfs_single_node_storage_adr.md)
- [Independent secret gates in Linux CI](adr/secret_scan_ci_adr.md)
- [Grafana-managed alerts for task churn, log storms and Loki archives](adr/workload_churn_log_storm_alerts_adr.md)

## Troubleshooting notes

Small, generic notes in [troubleshoot/](https://github.com/FarDust/homelab-stack/tree/main/docs/troubleshoot); the vault sync turns their links into wikilinks.

- Database pooling: [pool versus server idle-session timeout](troubleshoot/postgres-client-pool-vs-server-idle-session-timeout.md), [triage](troubleshoot/postgres-idle-session-timeout-triage.md), [pool liveness settings](troubleshoot/connection-pool-liveness-settings.md), [warning printed by every credentialless client](troubleshoot/warning-printed-by-every-credentialless-client.md).
- Secrets in output: [`docker stack config` prints resolved secrets](troubleshoot/docker-stack-config-prints-resolved-secrets.md), [scrubbing a leaked secret](troubleshoot/scrubbing-a-leaked-secret-from-transcripts.md).
- Docker networking: [published ports unreachable from containers (Docker 29.8)](troubleshoot/docker-29-8-published-ports-unreachable-from-containers.md), [gwbridge ingress DNAT remediation](troubleshoot/gwbridge-ingress-dnat-remediation.md), [gwbridge return routing](troubleshoot/docker-gwbridge-return-routing.md), [reversible live network changes](troubleshoot/dead-man-switch-for-live-network-changes.md).
- LiteLLM local fallback: [design](troubleshoot/litellm-local-text-only-fallback-design.md), [tool requests excluded](troubleshoot/litellm-tool-requests-excluded-from-local-fallback.md), [testing egress cost](troubleshoot/litellm-fallback-testing-egress-cost.md), [config version rollback](troubleshoot/litellm-config-version-rollback.md), [cold start versus caller timeout](troubleshoot/local-model-cold-start-versus-caller-timeout.md).
- Storage: [Loki failover restore](troubleshoot/loki-failover-restore.md), [rclone volumes](troubleshoot/rclone.md).
- Disk I/O: [ephemeral test databases belong in memory](troubleshoot/ephemeral-test-databases-belong-in-memory.md).
- Node loss and the WSL node: [node loss with a retained boot volume](troubleshoot/node-loss-with-retained-boot-volume.md), [capacity retry loops](troubleshoot/capacity-retry-loops-need-caps-and-fail-closed-state.md), [data disk after a WSL VM rebuild](troubleshoot/wsl-ephemeral-node-data-disk-after-vm-rebuild.md), [exec failure is not guest down](troubleshoot/wsl-exec-failure-is-not-guest-down.md), [WSL and Tailscale MTU black hole](troubleshoot/wsl-tailscale-mtu-black-hole.md).

## Examples

Review-only compose fragments in [examples/](https://github.com/FarDust/homelab-stack/tree/main/docs/examples): Pterodactyl DB rotation, panel v1 upgrade overlay, Wings GCS backup volume and native GCS S3 settings. Merge them into the reconciled live stack; never deploy them alone.
