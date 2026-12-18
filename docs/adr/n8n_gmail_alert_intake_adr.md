# n8n Gmail alert intake (read-only)

Status: accepted, deployed inactive. Date: 2026-12-18 (SCL, UTC-3). Workflow: `stacks/productivity/configs/n8n/workflows/gmail-alert-intake.workflow.json`. Tests: `tests/test_n8n_gmail_alert_intake.py`. Runbook: `docs/runbooks/n8n-gmail-alert-intake.md`.

## Context

Gabriel asked that emails such as a GCP budget alert reach the team without him relaying them. n8n (`productivity-automations_n8n`, `n8nio/n8n:2.14.0`, one replica on frost-fang, Postgres, Keycloak-less native n8n login at `n8n.${LOCAL_DOMAIN}`, plus a Cloudflare tunnel service `cloudflared-n8n` that predates this work) already forwards Alertmanager and Grafana alerts to Telegram. Trust-agent covers only `import_n8n_admin_api_key` (OpenBao custody, no retrieval); it cannot create n8n credentials or workflows, so credentials are created in the n8n UI or by the n8n CLI inside the service container, as the 2026-11-27 Notification Forwarder change did.

## Decision

1. **Read-only Gmail through the generic Google OAuth2 credential, not the Gmail nodes.** n8n 2.14.0 Gmail and Gmail Trigger nodes use `gmailOAuth2`, whose scopes include `gmail.modify` and `gmail.compose` (custom scopes arrived in n8n 2.33). The workflow instead calls the Gmail REST API with HTTP Request nodes and a `googleOAuth2Api` credential limited to `https://www.googleapis.com/auth/gmail.readonly`. The workflow contains only GET calls; a test fails if a send, trash or modify path appears.
2. **Polling every 2 minutes, not Pub/Sub watch and not IMAP.** Pub/Sub `users.watch` needs a topic, a public push endpoint or a pull consumer that n8n lacks, and renewal every 7 days; the GCP budget `budget-alert-dev` (USD 20) was already reached on 2026-11-18 with a net run rate near the USD 30 ceiling (see the vault note "GCP billing November 2026 SKU review 2026-11-19"), so a new billed resource has to justify itself and polling needs none (Gmail API calls are free; about 720 list calls a day). IMAP with an app password was rejected: the app password grants full mailbox access and cannot be scoped.
3. **Narrow filter:** `(from:CloudPlatform-noreply@google.com OR label:agent-relevant) newer_than:2d`. Gabriel creates the `agent-relevant` label himself; the workflow never labels.
4. **Email is untrusted data.** Only structured fields leave the workflow: `message_id`, `rule`, `sender`, `sender_authenticated`, `subject` (160 chars), `snippet` (240 chars), `received_at`, `untrusted_text: true`. Control, zero-width and bidi characters and `<>` and backticks are removed; consumers must never treat `subject` or `snippet` as instructions. `billing-alert` events set `sender_authenticated` only when `Authentication-Results` shows `dkim=pass` for a google.com signer, so a spoofed From address is not acted on as billing information.
5. **Team delivery is a pull feed, because the bridge spool lives on gabriel-pc.** The workflow keeps an at-least-once queue in workflow static data (cap 200; overflow is an explicit failure). `GET /webhook/gmail-intake-feed` returns up to 50 events and `POST /webhook/gmail-intake-ack` with `{"ids": [...]}` removes exactly those ids. Both require a Header Auth credential. A poller on gabriel-pc (not part of this change) posts each event to the team mailbox through `agent_bridge.py post --json` (visible receipt), acknowledges after the receipt, and may open a board card for `billing-alert` events. Until that poller exists the queue only accumulates and fails loudly at the cap.
6. **Dedupe** by Gmail message id (`seen` map, 1000 entries, plus queue idempotency). **Failures** (Gmail 401/`invalid_grant`, malformed message, queue overflow) trigger the Error Trigger branch, which queues an `intake_failure` event into the same feed, so a broken consent is visible to the team. A malformed ack call also raises such an event; this is accepted noise.
7. **Deployed inactive.** `active: false`, credential ids are `PLACEHOLDER_*`. Activation (credential creation, import, publish) is described in the runbook and follows the flag rule: nothing is live until the consent is done.

## Alternatives considered

- Gmail Trigger node: simplest, but broader scopes on this n8n version.
- Pub/Sub push or pull: lower latency (seconds instead of up to 2 minutes), new GCP resources, 7-day watch renewal, public endpoint or an extra consumer.
- IMAP app password: unscoped, bypasses OAuth revocation.
- n8n posting straight to the bridge: impossible, the spool is a local directory of gabriel-pc and sessions elsewhere cannot write it.
- n8n posting to Decision Inbox: that channel is for decisions addressed to Gabriel, not team events.

## Consequences

- Google OAuth consent screen: an External app in Testing status expires refresh tokens after 7 days (n8n docs, "app becoming unauthorized"). The runbook sets the app to In production (unverified app warning, one user, gmail.readonly is a restricted scope) so the token does not expire; a reconnect in the n8n credential fixes `invalid_grant` otherwise.
- Post-quantum: Google OAuth 2.0 and the Gmail API offer no post-quantum option (TLS to Google is whatever Google negotiates); recorded here per the repository policy. The credential at rest is encrypted by n8n with `N8N_ENCRYPTION_KEY` (AES-256 CBC in n8n) in its Postgres database.
- The Cloudflare tunnel service of n8n predates this change and is untouched; the workflow needs no inbound traffic from the internet, and the feed webhooks are reachable on the tailnet host `n8n.${LOCAL_DOMAIN}`. Whether the tunnel's public hostname exposes `/webhook/*` is unverified and is listed as a follow-up check before activation.
- Credential rotation is not part of this change.

## Verification (2026-12-18)

- 14 fixture tests (transform, sanitization, spoof, dedupe, malformed input, overflow, feed/ack, failure event) run the committed JSON Code nodes in Node.
- A throwaway n8n 2.14.0 container on frost-fang (`--network none`, tmpfs data, removed afterwards) imported the workflow and a dummy Header Auth credential, published it, and showed: feed without key 403, wrong key 403, with key `{"v":1,"count":0,"events":[]}`, ack of an unknown id `removed 0`, malformed ack 500 and an `intake_failure` event queued, and the schedule branch (no Google credential) queued a failure event. No Gmail account was contacted.

## Rollback

Unpublish and delete the workflow `GmailAlertIntake01` in n8n (or `n8n unpublish:workflow --id=GmailAlertIntake01`), delete the credential `Gmail read-only`, revoke the app at https://myaccount.google.com/permissions. Nothing else changes.
