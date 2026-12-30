# Keycloak runs two instances on the two stable nodes

Status: accepted, 2026-12-23. Replaces the single-instance placement of [keycloak_pinned_placement_adr.md](keycloak_pinned_placement_adr.md).

## Context

On 2026-12-23 the only Keycloak task was killed several times while the build node was saturated. The process was not broken: Docker could not start the health check command within its timeout, four times in a row, and Swarm replaced the task. The next task needed longer than the 60 s start period to boot on the same busy node and was killed too. Login depended on one process, one node and a health check that treated slowness as death.

## Decision

1. **Two instances, one per node**, on the nodes labelled `storage.manager` that are not ephemeral. The ephemeral node is never eligible and is not needed for login.
2. **Clustering with what the image already has.** Keycloak 26.4 uses the `jdbc-ping` stack: instances find each other through a database table and talk over the internal overlay (ports 7800 and 57800) with mutual TLS whose certificate Keycloak keeps in the database. Nothing new is published. The bind address is chosen by pattern because the container has several private interfaces, with `SITE_LOCAL` as fallback: if the network is recreated with another subnet, login still starts, and instances that cannot see each other show up as not ready in the Grafana warning. Traffic between nodes already runs inside the Tailscale tunnel. User sessions are stored in the database, so they survive the loss of an instance. A login that is halfway (password page open, code not yet exchanged) lives only in the shared cache, so the instances must really see each other across nodes.
3. **Traefik decides who gets traffic, Docker only replaces what is dead.** Traefik asks `/health/ready` on the management port every 5 s and drops an instance that refuses at once, or one that does not answer within 15 s. That check asks the database, which both instances share, so a short timeout would drop both when the database is slow. Docker checks `/health/live` with 12 retries and a 300 s start period, so a slow node no longer kills a working instance. A cookie keeps a browser on one instance, which Keycloak recommends before 26.6, and a failed connection is retried once. The retry helps clients without the cookie; a browser whose instance just died can see errors until Traefik drops it.
4. **Restart after any exit**, without an attempt limit, for Keycloak, its database and oauth2-proxy.
5. **oauth2-proxy also runs twice.** Its session is in the browser cookie, so the copies share nothing. Other services reach it through the Swarm address, so it has a Docker health check that keeps a copy out until it answers.
6. **Updates are `stop-first`, one at a time.** With one instance per node and two nodes there is no free slot for `start-first`. The first rollout has one short gap: the old instance had bound its cluster port to a Docker bridge address that other nodes cannot reach, so it cannot pair with a new one. Two instances only cluster safely with the same Keycloak version: a minor or major upgrade still needs both stopped.
7. Grafana warns when either service has had fewer copies than desired, or Traefik fewer ready Keycloak instances, for 10 minutes (`identity_redundancy_lost`).
8. **The shared middleware `oauth2-proxy-forward-auth` belongs to oauth2-proxy** (added 2026-12-29). Traefik drops the labels of a service that has no running task. The middleware was defined on Loki, so each Loki stop also took down the routes of other stacks that use it. Deploy `oauth2-proxy` before `loki`: two equal definitions can exist together, none cannot.

## What this does not cover

| Lost | Login |
|---|---|
| One Keycloak or oauth2-proxy instance | keeps working after a pause of seconds (measured below) |
| The ephemeral node | keeps working |
| A node so busy that `keycloak-db` needs more than about 5 to 15 s to answer | **stops** until it answers again: both instances use that database |
| `keycloak-db`, or the node it runs on (load tier heavy) | **stops** until the standby is promoted by hand, see [keycloak_db_standby_adr.md](keycloak_db_standby_adr.md) |
| The Swarm manager | **stops**: Traefik, the only entry point, runs there |

A second Keycloak does not remove either of the last two. The database options:

- **A streaming standby on the other node, promoted by hand.** Chosen, see [keycloak_db_standby_adr.md](keycloak_db_standby_adr.md).
- Move the database to the manager. This was the recommendation here at first; the owner rejected it because that node has very little CPU.
- Patroni or a similar cluster: automatic failover needs a third stable voter, which this cluster does not have.
- A shared or network volume: moves the single point to the storage and risks corruption if two servers start.

A second entry point would need a second manager or a floating address, and a Swarm with two managers loses its quorum when either is lost. That needs a third stable node.

## Alternatives

- Only relax the health check: removes the cause seen here, but any restart still stops login.
- Three instances: only two stable nodes exist.

## Verification

- `tests/test_keycloak_two_instances.py`.
- In a throwaway pair with the same image and its own database, an instance was killed with SIGKILL: a session created on it was refreshed on the other one every second without an error, and the killed instance rejoined.
- Live: stop one task while a probe refreshes a session through the public address every second. Record the longest gap. Also complete a full code login whose token exchange goes to the other instance, on the other node.

### Measured in production, 2026-12-23

Clients refreshed a session through the public address about once a second, with a 5 s request timeout: one without the cookie and one tied to each instance. The figure is the longest time between two good answers.

| Event | Client without cookie | Browser on the stopped instance | Browser on the other one |
|---|---|---|---|
| Orderly stop (SIGTERM), either node | 7 to 17 s | 12 to 19 s | 1 to 7 s |
| SIGKILL, either node | about 12 s | 12 to 28 s | about 12 s or less |

All sessions were still valid afterwards. Swarm had both instances running again 45 to 95 s after each stop. oauth2-proxy lost one or two requests per stop. A full code login worked with the page, the password step and the token exchange on different nodes. The first rollout from one to two instances stopped login for 63 s, and the database restart before it for less than 10 s.

The loss of a whole node was not tested; the table above follows from where the database and Traefik run.

### Next improvement: a shorter connection timeout

A container that is gone does not refuse connections, it stays silent, so Traefik waits. A `serversTransport` with a dial timeout of about 2 s, used only by this service, would shorten the pause and keep the 15 s tolerance for a slow database, because the health check uses the same transport. It has to be defined in the file provider, which is an immutable Swarm config, so it needs a Traefik redeploy that briefly affects every service. Do it together with the next planned Traefik change: first the definition, then the label on Keycloak.

## Rollback

Revert the change and redeploy `keycloak`, `keycloak-db` and `oauth2-proxy` with `cluster-utils deploy service`. The database schema does not change. Add `identity_redundancy_lost` to `deleteRules` and redeploy `grafana` with `--bump-config`.
