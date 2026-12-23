# Login alert that does not depend on Alertmanager

Status: accepted, 2026-12-23.

## Context

Keycloak was unavailable on 2026-12-23 from about 17:43 to 17:51 UTC and nobody was told. The standalone Alertmanager had been at zero replicas for about 12 hours: its task moved to the ephemeral node, three image pulls failed and `max_attempts: 3` was spent. Prometheus counted 11,536 dropped notifications. The replica alerts (`SwarmReplicatedServiceUnderDesired`, `SwarmServiceNoRunningReplicas`) exist only in Prometheus, so they had no way out. The blackbox exporter was down as well, stuck preparing a task after a registry DNS timeout, and the Grafana ingress rules read missing data as healthy (`noDataState: OK`). Nothing probed Keycloak.

Grafana sends its own alerts through its built-in Alertmanager, so its broadcast contact point kept working during those hours.

## Decision

1. The blackbox exporter probes login through the public entry point, as a client does: the OIDC discovery document (module `oidc_discovery`) and the token endpoint (module `oidc_token_endpoint`, a request without `grant_type`, which a working endpoint answers with 400 `invalid_request`). No credential is used. The targets hold the real domain, so they live in the private targets file with `monitor_group: identity_login`.
2. Grafana group `Identity login alerts`, evaluated every 30 s, `tier: core`, so the existing policy sends it to the broadcast contact point and to the routine webhook:
   - `identity_login_unavailable`: a login probe fails for 1 minute;
   - `identity_no_running_task`: Keycloak, its database or oauth2-proxy has no running task for 1 minute;
   - `alert_delivery_broken`: Alertmanager or the blackbox exporter has no running task, or Prometheus drops notifications, for 5 minutes.
   Missing data and query errors raise these alerts, because a blind check is not a healthy one.
3. Prometheus group `identity-login` repeats the login condition for the Alertmanager path and adds `GrafanaAlertingDown`, so each alert sender is watched by the other.
4. Alertmanager stays off the ephemeral node and restarts without an attempt limit. The blackbox exporter is pinned by version and digest.
5. The paused bucket egress exporter mounts a committed empty document by default (`GCP_EGRESS_CREDENTIALS_FILE`). Its missing credential file blocked every deploy of `main-monitoring`, including the repair of the blackbox exporter.

## Alternatives

- Only Prometheus rules: rejected, this is the path that failed.
- Gatus alerting: Gatus already probes the Keycloak root every 5 minutes, but it has no alert channel configured, and adding one creates a third notification policy.
- A real login with a test user: covers the password form too, but needs a stored credential and a realm change.

## Consequences

- Detection takes about 1.5 to 3 minutes: a 15 s scrape, 1 minute of persistence, 30 s evaluation and 30 s of notification grouping.
- The token probe reaches the realm and the endpoint. It does not prove that a password login succeeds, and Keycloak can serve cached realm data while its database is down; the zero-task rule covers the database service.
- Grafana, Prometheus and the ingress run on the Swarm manager. If that node is down, no alert leaves the cluster. An external dead-man check is still missing.

## Verification

- `promtool test rules tests/prometheus/identity-login-alerts.test.yml`, `blackbox_exporter --config.check` and `tests/test_identity_login_alert.py`.
- Live: both probes return `probe_success` 1, a probe of a wrong realm returns 0, and a temporary rule titled as a test reaches the broadcast contact point.

## Rollback

Revert the change and redeploy `blackbox-exporter`, `prometheus`, `grafana` and `alertmanager` with `cluster-utils deploy service`. The previous Swarm configs stay available because the config names carry a new revision suffix.
