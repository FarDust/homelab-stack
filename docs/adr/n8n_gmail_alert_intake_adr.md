# n8n Gmail alert intake (read-only)

Status: accepted, committed inactive; not imported into the live n8n. Date: 2026-12-18 (SCL, UTC-3). Workflow: `stacks/productivity/configs/n8n/workflows/gmail-alert-intake.workflow.json`. Tests: `tests/test_n8n_gmail_alert_intake.py`. Runbook: `docs/runbooks/n8n-gmail-alert-intake.md`.

## Context

Gabriel asked that emails such as a GCP budget alert reach the team without him relaying them. n8n (`productivity-automations_n8n`, `n8nio/n8n:2.14.0`, one replica on `<worker-node>`, Postgres, Keycloak-less native n8n login at `n8n.${LOCAL_DOMAIN}`, plus a Cloudflare tunnel service `cloudflared-n8n` that predates this work) already forwards Alertmanager and Grafana alerts to Telegram. Trust-agent covers only `import_n8n_admin_api_key` (OpenBao custody, no retrieval); it cannot create n8n credentials or workflows, so credentials are created in the n8n UI or by the n8n CLI inside the service container, as the 2026-11-27 Notification Forwarder change did.

## Decision

1. **Read-only Gmail through the generic Google OAuth2 credential, not the Gmail nodes.** n8n 2.14.0 Gmail and Gmail Trigger nodes use `gmailOAuth2`, whose scopes include `gmail.modify` and `gmail.compose` (custom scopes arrived in n8n 2.33). The workflow instead calls the Gmail REST API with HTTP Request nodes and a `googleOAuth2Api` credential limited to `https://www.googleapis.com/auth/gmail.readonly`. The workflow contains only GET calls; a test fails if a send, trash or modify path appears.
2. **Polling every 2 minutes, not Pub/Sub watch and not IMAP.** Pub/Sub `users.watch` needs a topic, a public push endpoint or a pull consumer that n8n lacks, and renewal every 7 days; polling needs no billed resource (Gmail API calls are free; about 720 list calls a day). IMAP with an app password was rejected: the app password grants full mailbox access and cannot be scoped.
3. **Narrow filter:** `(from:CloudPlatform-noreply@google.com OR label:agent-relevant) newer_than:2d`. Gabriel creates the `agent-relevant` label himself; the workflow never labels.
4. **Email is untrusted data.** Only structured fields leave the workflow: `message_id`, `rule`, `sender`, `sender_authenticated`, `subject` (160 chars), `snippet` (240 chars), `received_at`, `untrusted_text: true`. Control, format and invisible characters (Unicode `Cc`, `Cf` and default-ignorable, which include bidi controls and tag characters), `<>` and backticks are removed, also when they arrive as HTML entities; consumers must never treat `subject` or `snippet` as instructions. `billing-alert` events set `sender_authenticated` only when `Authentication-Results` shows `dkim=pass` for a google.com signer, so a spoofed From address is not acted on as billing information.
5. **Team delivery is a pull feed, because the bridge spool lives on gabriel-pc.** Events are rows of the n8n Data Table `gmail_alert_intake` (`message_id`, `event`, `queued_at`, `delivered_at`), stored in n8n's own PostgreSQL. `GET /webhook/gmail-intake-feed` returns the oldest 50 undelivered events and the total `count`; `POST /webhook/gmail-intake-ack` with `{"ids": [...]}` sets `delivered_at` on those rows and answers which ids were `acknowledged` and which are `unknown`. Delivery is at least once: an event stays in the feed until it is acknowledged. Both require a Header Auth credential. A poller on gabriel-pc (not part of this change) posts each event to the team mailbox through `agent_bridge.py post --json` (visible receipt), acknowledges after the receipt, and may open a board card for a `billing-alert` event only when `sender_authenticated` is true: `rule` follows the From address, which anyone can write. Until that poller exists the undelivered rows only accumulate.
6. **State in rows, not in workflow static data.** n8n saves static data as one document when an execution ends, so a poll that overlaps an acknowledgement overwrites it: an acknowledged event returns or a queued event is lost. Row operations touch only their own row. The poll skips ids that already have a row and writes with an upsert that never changes `delivered_at`. Two overlapping polls can still insert the same id twice, because the table has no unique constraint; the feed lists an id once and the acknowledgement closes every row with that id. Rows delivered more than 30 days ago are dropped; undelivered rows are never dropped.
7. **Failures are visible and separate.** A message without the expected fields becomes an `intake_failure` event under its own id. A message that cannot be fetched keeps no row, so the next poll asks again, and one notice per hour names those ids. In both cases the other messages of the poll continue. A failed execution (Gmail 401, `invalid_grant`, page limit reached, malformed ack) reaches the Error Trigger branch, which stores one `intake_failure` event per error text and hour, so a broken consent does not flood the feed. A failure that is acknowledged and goes on shows again in the next hour. If n8n's database is down, neither branch can store anything; the n8n service health check covers that case.
8. **Authentication of the sender.** Only an `Authentication-Results` header written by `mx.google.com` counts. Quoted strings and comments, nested ones too, are removed, and an unbalanced header does not count. One single `dkim=pass` result must name `google.com` as its only signer. A pass by another signer next to a mention of google.com does not count.
9. **Every page is read.** The list call follows `nextPageToken` for up to 20 pages of 100 and fails when messages remain after that. The query covers two days: after a longer outage, older alerts are not listed (see the runbook).
10. **Deployed inactive.** `active: false`, credential ids are `PLACEHOLDER_*`. Activation (credential creation, import, publish) is described in the runbook and follows the flag rule: nothing is live until the consent is done.

## Alternatives considered

- Gmail Trigger node: simplest, but broader scopes on this n8n version.
- Pub/Sub push or pull: lower latency (seconds instead of up to 2 minutes), new GCP resources, 7-day watch renewal, public endpoint or an extra consumer.
- IMAP app password: unscoped, bypasses OAuth revocation.
- n8n posting straight to the bridge: impossible, the spool is a local directory of gabriel-pc and sessions elsewhere cannot write it.
- n8n posting to Decision Inbox: that channel is for decisions addressed to Gabriel, not team events.
- Workflow static data for the queue and the seen ids (first version of this change): replaced before release because of the lost updates in point 6.
- The Postgres node with an own table: gives a unique constraint, but needs a new database role and credential for one small table. The Data Table node is first-party in n8n 2.14.0 and needs neither.

## Consequences

- Google OAuth consent screen: an External app in Testing status expires refresh tokens after 7 days (n8n docs, "app becoming unauthorized"). The runbook sets the app to In production (unverified app warning, one user, gmail.readonly is a restricted scope) so the token does not expire; a reconnect in the n8n credential fixes `invalid_grant` otherwise.
- Post-quantum: Google OAuth 2.0 and the Gmail API offer no post-quantum option (TLS to Google is whatever Google negotiates); recorded here per the repository policy. The credential at rest is encrypted by n8n with `N8N_ENCRYPTION_KEY` (AES-256 CBC in n8n) in its Postgres database.
- The Cloudflare tunnel service of n8n predates this change and is untouched; the workflow needs no inbound traffic from the internet, and the feed webhooks are reachable on the tailnet host `n8n.${LOCAL_DOMAIN}`. Whether the tunnel's public hostname exposes `/webhook/*` is unverified and is listed as a follow-up check before activation.
- Credential rotation is not part of this change.

## Verification (2026-12-23)

- Fixture tests run the committed JSON Code nodes in Node: transform, sanitization, spoofed and foreign signatures, paging, page limit, malformed messages, feed, acknowledgement, failure grouping.
- A throwaway n8n 2.14.0 container on an internal Docker network with a mock Gmail (SQLite, removed afterwards; the live n8n uses PostgreSQL) imported and published the workflow. Two list pages gave three ids; the two good messages became alerts with `sender_authenticated: true` and the one without a From header became its own failure. A message that always answered 404 did not stop the others and produced one notice. Later polls fetched no message twice. After the acknowledgement of one id the next feeds no longer listed it, across further polls. Feed without or with a wrong key: 403. A malformed acknowledgement: 500 and one failure event. Repeated 401 answers: one failure event. No Gmail account was contacted.
- The tunnel exposure listed under Consequences was not checked.

## Rollback

Unpublish and delete the workflow `GmailAlertIntake01` in n8n (or `n8n unpublish:workflow --id=GmailAlertIntake01`), delete the credentials `Gmail read-only (gmail.readonly)` and `Gmail intake feed header`, delete the Data Table `gmail_alert_intake` (it holds sender, subject and snippet of stored mail), revoke the app at https://myaccount.google.com/permissions. Nothing else changes.
