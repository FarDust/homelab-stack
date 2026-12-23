# Bucket egress guard

## Context

In December 2026 two new egress lines pushed the monthly cloud spend past its budget: reads of one bucket by an rclone mount from outside Google (hundreds of GiB in a few days, observed as 74 to 223 GiB per day against a baseline of a few GiB) and image pulls by CI runners. Both are billed per GiB leaving Google. The billing alert fired only when the budget was already spent, days after the first large day, because nothing watched the bytes themselves.

Cloud Monitoring publishes `storage.googleapis.com/network/sent_bytes_count` per bucket within minutes, as a delta metric. Artifact Registry publishes no egress byte metric (checked against the metric list; its metrics are request counts and storage size), so registry egress is covered at the source instead: CI workflows read metadata without pulling layers and declare each remaining pull (see `comfyui_python312_cuda128_image_adr.md` in the custom image repository).

## Decision

- Run the Prometheus community Stackdriver exporter (Apache-2.0, first-party Prometheus project) as `main-monitoring_gcp-egress-exporter`, restricted to the one metric type and one bucket through `--monitoring.metrics-prefixes` and `--monitoring.filters`, with `--monitoring.aggregate-deltas` so the delta becomes a counter that `increase()` can read. It only reads Cloud Monitoring.
- Scrape it as job `gcp-egress-exporter` through `tasks.gcp-egress-exporter:9255`.
- Alert in group `gcp-egress-guard` of `stacks/main/configs/prometheus/alert.rules`, routed by the existing single Alertmanager route (warning, tier maintenance, no new receiver):
  - `GcpBucketEgressDailyHigh`: more than 20 GiB in 24 h for 10 minutes (about 1.7 USD a day at the observed 0.087 USD per GiB);
  - `GcpBucketEgressBurst`: more than 10 GiB in 1 h for 5 minutes (the early signal: the December days averaged 9 GiB per hour for a day);
  - `GcpEgressExporterDown`: the target unreachable for 30 minutes (no target exists while the service is paused);
  - `GcpEgressExporterScrapeFailing`: `stackdriver_monitoring_last_scrape_error == 1` for 15 minutes. The exporter stays up (`up == 1`) when access or the Monitoring API fails, so `up` alone would leave the guard silently blind;
  - `GcpEgressExporterScrapeStale`: the last scrape timestamp older than 15 minutes for 10 minutes;
  - `GcpEgressMetricAbsent` (info): the exporter is up but no bucket series exists for 24 hours (a wrong bucket filter, or an idle bucket: series live 26 hours after the last data point and an idle bucket has none, so the alert asks for a console check instead of asserting a fault).
- The metric counts all bytes the bucket sent. Cloud Monitoring offers no label that separates internet egress from same-region reads by Google services (free), so the alerts measure an upper bound of billed egress and say so in their descriptions.
- The scrape job sets `honor_timestamps: false`. The exporter keeps exporting uncollected delta counters at their current value with the old Cloud Monitoring timestamp; with timestamps honored (the default) Prometheus rejects those samples as a duplicate timestamp with a different value, and the next sample then looks like a larger increase (the exporter's delta-aggregation guide). Scrape time is used instead, so `increase()` sees every sample.
- Bucket and project come from `GCP_EGRESS_BUCKET_NAME` and `GCP_EGRESS_PROJECT_ID` (environment contract, empty defaults, no identifiers in the repository). The credential is the Swarm secret `gcp_egress_exporter_credentials`.
- Deploy the service paused (`replicas: 0`) because its credential does not exist yet. Creating it is an identity change that goes through the trust agent and the infrastructure repository, not through this change.

### Activation (owner action)

1. In the infrastructure repository, create a dedicated service account for the exporter with only `roles/monitoring.viewer` on the project that owns the bucket, and a credential for the Swarm secret through the trust agent (custody and rotation per its rules).
2. Write the credential to `secrets/gcp_egress_exporter/credentials` on the manager, set `GCP_EGRESS_CREDENTIALS_FILE=../../secrets/gcp_egress_exporter/credentials` and set `GCP_EGRESS_PROJECT_ID` and `GCP_EGRESS_BUCKET_NAME` in the live `.env`.
3. Set `replicas: 1`, bump `CONFIG_VERSION` and deploy the single service with `cluster-utils deploy service main-monitoring gcp-egress-exporter --bump-config`; reload Prometheus the same way as in the build-node CPU pressure ADR (new config version, service update, no daemon restart).
4. Verify: the `gcp-egress-exporter` target is `up`, `stackdriver_gcs_bucket_storage_googleapis_com_network_sent_bytes_count` has one series for the bucket and its 24 h increase matches the console value within a few percent.

## Alternatives

- A Cloud Monitoring alert policy on the same metric: rejected for now, it is a change in the cloud project outside this repository and would add a second alert path next to the cluster's single one.
- A Cloud Billing budget scoped to Artifact Registry or Cloud Storage: not changed here (billing edits are the owner's); it remains the only way to alert on registry egress dollars and is worth a decision.
- A custom script writing node-exporter textfile metrics: rejected, the maintained exporter already implements delta aggregation and label handling.
- Node network counters from node-exporter: rejected, measured as 5 MB per day on every node on 2026-12-18 because node-exporter runs in its own network namespace, so the counters do not see the mount traffic.

## Consequences

- Egress is visible within about 10 minutes (metric interval 5 minutes, offset 3 minutes) instead of at the next billing report.
- The counter lives in the exporter's memory: a restart loses history, so a daily alert can under-report for up to 24 hours after a restart (the burst alert still works).
- Until the credential exists the guard is inactive and the alerts cannot fire; this is a stated gap, not a working guard.
- The exporter makes one Monitoring API list call per scrape (60 s); Cloud Monitoring reads under the free allotment cost nothing.

## Verification

- `promtool check rules` and `promtool test rules tests/prometheus/gcp-egress-alerts.test.yml` (CI job `check-main-monitoring`): burst and daily thresholds fire on synthetic data, quiet traffic stays quiet, a counter reset still counts, and the down alert needs a real target.
- `tests/test_gcp_egress_guard.py` checks the service is read-only, paused, scoped to one metric and bucket, uses the secret file, keeps identifiers out and matches the scrape job and alert group.
- `uv run --script scripts/env_contract.py check` passes with the two new variables.
- Live metric names and labels are unverified until activation (the service is paused); step 4 of the activation is the check.

## Rollback

Set `replicas: 0` (already the default) or remove the service, the scrape job and the `gcp-egress-guard` group; no data is written anywhere else.
