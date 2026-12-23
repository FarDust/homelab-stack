# Login alert that does not depend on Alertmanager

Status: accepted, 2026-12-23.

## Context

Keycloak was unavailable on 2026-12-23 from about 17:43 to 17:51 UTC and nobody was told. The standalone Alertmanager had been at zero replicas for about 12 hours: its task moved to the ephemeral node, three image pulls failed and `max_attempts: 3` was spent. Prometheus counted 11,536 dropped notifications. The replica alerts (`SwarmReplicatedServiceUnderDesired`, `SwarmServiceNoRunningReplicas`) exist only in Prometheus, so they had no way out. The blackbox exporter was down as well, stuck preparing a task after a registry DNS timeout, and the Grafana ingress rules read missing data as healthy (`noDataState: OK`). Nothing probed Keycloak.

Grafana sends its own alerts through its built-in Alertmanager, so its broadcast contact point kept working during those hours.

## Decision

1. The blackbox exporter probes login through the public entry point, as a client does: the OIDC discovery document (module `oidc_discovery`) and the token endpoint (module `oidc_token_endpoint`, a request without `grant_type`, which a working endpoint answers with 400 `invalid_request`). No credential is used. The targets hold the real domain, so they live in the private targets file with `monitor_group: identity_login`.
2. Grafana group `Identity login alerts`, evaluated every 30 s, `tier: core`, so the existing policy sends it to the broadcast contact point and to the routine webhook:
   - `identity_login_unavailable`: a login probe fails for 1 minute;
   - `identity_no_running_task`: Keycloak, its database or oauth2-proxy has no running task for 2 minutes;
   - `alert_delivery_broken`: Alertmanager or the blackbox exporter has no running task, or Prometheus drops notifications, for 5 minutes.
   Each rule reads one Prometheus recording rule (`identity_login:probe:state`, `identity_login:tasks:state`, `alert_delivery:tasks:state`) that lists every expected probe and service: 1 or more is healthy, 0 is down, -1 is blind. One missing series therefore raises the alert even while its neighbours report, a stale second replica snapshot is ignored, and `promtool` tests the logic in CI. The message says "blind" or "unknown" when the check has no answer, so a Prometheus outage is not reported as a Keycloak outage.
3. Prometheus group `identity-login` repeats the login condition for the Alertmanager path and adds `GrafanaAlertingDown`, so each alert sender is watched by the other. The two directions are not equal: Alertmanager has a single receiver, the routine webhook, so a Grafana outage does not reach the broadcast contact point directly.
4. Alertmanager stays off the ephemeral node and restarts without an attempt limit. With the leader also excluded, one node is eligible today; if that node is lost, Alertmanager stays down and `alert_delivery_broken` reports it through Grafana. The blackbox exporter is pinned by version and digest.
5. The paused bucket egress exporter mounts a committed empty document by default (`GCP_EGRESS_CREDENTIALS_FILE`). Its missing credential file blocked every deploy of `main-monitoring`, including the repair of the blackbox exporter.

## Alternatives

- Only Prometheus rules: rejected, this is the path that failed.
- Gatus alerting: Gatus already probes the Keycloak root every 5 minutes, but it has no alert channel configured, and adding one creates a third notification policy.
- A real login with a test user: covers the password form too, but needs a stored credential and a realm change.

## Consequences

- Detection takes about 1.5 to 3 minutes: a 15 s scrape, a 15 s rule evaluation, 1 minute of persistence, 30 s evaluation and 30 s of notification grouping.
- The token probe reaches the realm and the endpoint. It does not prove that a password login succeeds, and Keycloak can serve cached realm data while its database is down; the zero-task rule covers the database service.
- Grafana keeps its state in the shared PostgreSQL; an outage there can stop rule evaluation while Grafana still answers its scrape.
- Prometheus and the ingress run on the Swarm manager. Grafana may run on either stable node, so it can share a node with Alertmanager; if that node is lost, no alert leaves until Swarm starts Grafana on the other one. An external dead-man check is still missing.

## Verification

- `tests/test_identity_login_alert.py`, `blackbox_exporter --config.check` (run by hand), and the rule tests as CI runs them, from the repository root:

  ```bash
  docker run --rm -v "$PWD/stacks/main/configs/prometheus:/rules:ro" -v "$PWD/tests/prometheus:/tests:ro" \
    --entrypoint promtool prom/prometheus:v3.10.0 test rules /tests/identity-login-alerts.test.yml
  ```

- Live: both probes return `probe_success` 1, a probe of a wrong realm returns 0, and a temporary rule titled as a test reaches the broadcast contact point.

## Rollout order

The Grafana rules treat missing data as an alert, so they go last:

1. `blackbox-exporter`, which brings the two new modules.
2. The private targets file, then `prometheus`. Check that both `probe_success{monitor_group="identity_login"}` series are 1 and that the three state series hold no value below 1.
3. `alertmanager`, then `grafana`.

`grafana_alerting_behavioral_rules` is named by `CONFIG_VERSION` alone (`scripts/tests/test-grafana-config-version.sh` enforces it), so deploy `grafana` with `--bump-config` when that version already exists in Swarm.

## Rollback

Keep the `GCP_EGRESS_CREDENTIALS_FILE` default and its empty document when reverting: without them, `main-monitoring` is refused again until the real credential file exists.

Grafana keeps provisioned rules in its database, so removing them from the file does not delete them. Revert the rest of the change, add the uids `identity_login_unavailable`, `identity_no_running_task` and `alert_delivery_broken` to `deleteRules` in `behavioral_rules.yml`, and redeploy `grafana` first, with `--bump-config` because the file content differs from the one stored under the current version. Then remove the private targets and redeploy `prometheus`, `blackbox-exporter` and `alertmanager` with `cluster-utils deploy service`.
