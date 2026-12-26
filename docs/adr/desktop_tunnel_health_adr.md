# Managed desktop tunnel health

Status: proposed.

## Context

A managed desktop tunnel can take minutes to recover when its UDP handshake fails. An HTTP 200 from a desktop UI alone does not establish that its underlying agent backend is ready. The existing stable-node blackbox exporter also selected an AAAA record although its container had no IPv6 route, causing a misleading failure while the same node could reach the service over IPv4.

## Decision

Add an optional private `ingress_control_plane` target with the existing Grafana primary notification route. The dedicated `desktop_tunnel_health` module requires HTTPS, no redirects, HTTP 200, the desktop runtime and affirmative backend readiness fields. It selects IPv4 explicitly because this exporter has demonstrated IPv4 reachability and no IPv6 route. Existing modules and targets are untouched. The protected desktop tunnel URL belongs only in the private file described in [Private deployment](../homelab-private.md). Use the real client path from the stable exporter, with the existing 15-second scrape and two-minute ingress probe persistence; the existing alert-delivery watch covers missing exporters. A configured tunnel scrape with `up=0` overrides any retained probe result and fires the same ingress alert even when `probe_success` is absent. An unconfigured optional target contributes no series; it cannot trigger this rule. Keep certificate verification enabled. The check covers this IPv4 path and does not claim IPv6 availability or successful authenticated operations.

When the alert fires, the desktop operator uses the managed application's local listener and the existing cloudflared loopback `/ready` endpoint. An affirmative readiness response with at least one connection plus a healthy local backend means the public path differs; local backend failure with live connector indicates backend recovery; connector failure with healthy backend indicates tunnel transport. A zero-connection, failed or unavailable connector is a failure, not proof that the desktop backend has stopped. Use the application's managed recovery/owner workflow. Do not expose local metrics or initiate automatic desktop session restarts from the remote alert. Preserve the existing notification owner and independent alert-delivery safety net.

## Alternatives and consequences

The generic HTTP 2xx probe accepts a UI or redirect and on this deployment can select an unreachable IPv6 address. A second alerting service introduces competing notification routes. Exposing a connector readiness port would change the network boundary. The selected module remains optional, adds one scrape, and only a deployment with the private target configured gets new ingress alerts.

## Verification and rollout

Run the existing ingress alert fixture, blackbox configuration check, private target uniqueness check and the same dedicated module against a real endpoint, a closed port, and an HTTP 200 synthetic response with backend readiness false in a disposable instance. Check healthy, failing and missing-scrape PromQL fixtures, including a stale healthy sample coexisting with `up=0` and an unconfigured optional target. Verify the existing exporter and Grafana alert path, then use canonical service deploy with independent review: update blackbox exporter before the Prometheus private target configuration, verify `probe_success=1`, HTTP 200, TLS certificate validity and actual metric address family. Observe the Grafana rule and target labels. Roll back by removing only the private target and restoring prior exporter config through the canonical owner. No new endpoint is exposed.
