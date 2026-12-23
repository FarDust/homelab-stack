# Runbook: activate the n8n Gmail alert intake

Decision and design: `docs/adr/n8n_gmail_alert_intake_adr.md`. The workflow is committed inactive.

## One-time Google setup (Gabriel, in a browser)

1. Google Cloud console, the operator's project: APIs and Services, Library, enable **Gmail API** (free).
2. Google Auth Platform: audience **External**; add the operator Google account (`$OPERATOR_GOOGLE_EMAIL`) as test user; then **Publish app** so the status is In production (otherwise refresh tokens expire after 7 days). The scope screen lists only `https://www.googleapis.com/auth/gmail.readonly`.
3. Clients, Create client, type **Web application**, authorized redirect URI exactly `https://n8n.${LOCAL_DOMAIN}/rest/oauth2-credential/callback`. Keep the client id and secret for the next step.
4. In Gmail create the label `agent-relevant` (optional filter for other mail).

## n8n side (agent, after step 3)

1. In n8n (`https://n8n.${LOCAL_DOMAIN}`) create a credential **Google OAuth2 API** named `Gmail read-only (gmail.readonly)`, client id and secret from step 3, scope `https://www.googleapis.com/auth/gmail.readonly`, then **Sign in with Google** (Gabriel's single consent click; the "unverified app" warning is expected, choose Advanced, continue).
2. Create a **Header Auth** credential `Gmail intake feed header` (header `X-Feed-Key`, a generated value kept in gopass `n8n/gmail-intake-feed-key`).
3. Import `stacks/productivity/configs/n8n/workflows/gmail-alert-intake.workflow.json` with the n8n CLI inside the service container (as in the 2026-11-27 Notification Forwarder change), replace the two `PLACEHOLDER_*` credential ids with the real ones, set the workflow's error workflow to itself, publish it.
4. Verify with a message of your own: send a mail to the account and put the label `agent-relevant` on it. Within two minutes `GET /webhook/gmail-intake-feed` lists it. Deliver it to the team mailbox, confirm the receipt, and only then send its id to `POST /webhook/gmail-intake-ack`; the answer names it under `acknowledged` and the next feed call no longer lists it. Leave real billing alerts in the feed until the poller delivers them. The first genuine one must show `sender_authenticated: true`; if it does not, compare its `Authentication-Results` header with `googleSigned` in the `Sanitize` node and add it, redacted, as a test.

## Operating

- Failure signals: `intake_failure` events in the feed, n8n execution list. Equal errors share one event an hour. Stored events are visible in n8n under Data tables, `gmail_alert_intake`. `invalid_grant` means reconnect the credential.
- After an outage of more than two days: raise `newer_than:2d` in `List matching messages` to cover it and publish the change, wait for one successful poll, then set it back and publish again. Messages delivered more than 30 days ago would be listed again.
- Rollback: see the ADR.
