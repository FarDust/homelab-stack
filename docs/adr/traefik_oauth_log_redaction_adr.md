# Keep OAuth callback query credentials outside access telemetry

## Context

An access logger can receive an OAuth Authorization Code callback before the browser removes its query. Traefik's access-log body may retain that query even when the structured request path is query-free. The collector exporter queues telemetry in Redis before writing to Loki. Removing query data only when Grafana displays it leaves the original value in storage.

## Decision

Apply a Traefik-scoped OTTL transform in the existing logs pipeline, before batching and the persistent exporter queue. Keep Traefik access telemetry path-only by replacing nonempty URL queries with a fixed marker regardless of parameter spelling or encoding. This avoids relying on a growing list of credential parameter names. Preserve the path, method, response status, timing and other existing structured attributes. Other producers and Traefik non-access log bodies remain unchanged. The current access producer emits Common Log Format string bodies and RequestMethod attributes. Apply typed string guards to the access body and known URL fields, including the actual request_Referer field. Redact nonempty separate URL query attributes. Propagate unexpected transform failures to prevent an unprocessed record entering persistent storage.

This config-only change uses the existing maintained OpenTelemetry Collector Contrib transform processor and its RE2 regular-expression implementation. No new service, dependency, route, retention rule or network exposure is required. A router-specific logging opt-out would remove useful request evidence. Rewriting at Loki read time would leave persisted credentials intact. A browser query-clear action occurs after the original request, so it is complementary.

The logged query can originate in both ingress and app-specific web-server logs; query-free app log configuration remains the responsibility of the app owner. Existing stored records require a separate scoped custody and cleanup decision, including copies in backup storage. Do not treat a new processor as retroactive cleanup.

## Verification and rollout

- Validate the exact pinned Collector image with the complete rendered configuration and a synthetic OTLP callback event. Check that both the body and URL attributes are redacted while path, method, status and duration remain useful; verify encoded OAuth names, path-only ordinary query behavior, and other producers unchanged.
- Verify logging health, existing metrics pipeline, Loki ingestion and a synthetic callback after the canonical configuration release, then inspect the same bounded synthetic query for raw values. Confirm exporter queue behavior and logs without printing credentials.
- Roll back through the previous versioned Collector configuration if availability regresses. Retain the application query-free change independently. Record any historical deletion through Loki's supported API and backup owner procedure, with explicit scope and authorization.

References: [OpenTelemetry transformation](https://opentelemetry.io/docs/collector/transforming-telemetry/), [OAuth 2.0 security best current practice](https://www.rfc-editor.org/rfc/rfc9700.html), [Loki log entry deletion](https://grafana.com/docs/loki/latest/operations/storage/logs-deletion/).
