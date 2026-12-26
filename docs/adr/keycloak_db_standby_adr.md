# The Keycloak database gets a streaming standby, promoted by hand

Status: accepted, deployed 2026-12-24. Extends [keycloak_two_instances_adr.md](keycloak_two_instances_adr.md).

## Context

Keycloak runs two instances, but both use one PostgreSQL server with a local volume on the build node (`load.tier=heavy`). If that node is lost, login stops until the node returns, or until a backup is restored somewhere else.

The earlier proposal was to move the database to the manager. The owner rejected it on 2026-12-23: "No es posible replicarla o algo. porque fardustdev es un nodo con muy poca CPU" (cannot it be replicated instead, because the manager has very little CPU). So the primary stays where it is, and the question is what a copy costs and who promotes it.

## Measurements, 2026-12-23

| What | Value |
|---|---|
| Database | PostgreSQL 17.7, 44 MB, 99 MB on disk with WAL |
| WAL written | about 0.7 MB per hour, average of 5 days |
| Primary, 24 h | 0.02 % of one core, 77 MB peak memory |
| Standby, idle (disposable copy) | 3 ms of CPU in 30 s, 94 MB memory |
| Standby while the primary served 200 logins in 22 s | 39 ms of CPU (primary: 306 ms) |
| Manager | 2 CPUs, 67 % busy over 24 h, 5.7 GB memory available |
| Build node | 6 CPUs, 10.8 GB memory available, 5 GB disk free |

The manager's low CPU is not a problem for a standby. Disk on the build node is the scarce resource, so the replication slot has a limit.

## Decision

1. **One asynchronous streaming standby** on the other stable node, with its own local volume, from the same official image. The ephemeral node is not used and not needed.
2. **Its own stack**, `stacks/main/identity-replica.yml`. In the `identity` stack the database secret and the OpenBao config carry `CONFIG_VERSION` in their names, so a full deploy of that stack restarts both. A separate stack adds the standby without touching either.
3. **The standby prepares the primary itself** before its first clone: replication role, physical slot, one `pg_hba.conf` line and `max_slot_wal_keep_size=1GB`. All of it is applied with a configuration reload, never a restart, and it is safe to repeat. The standby therefore gets the primary's password; it holds a full copy of the same data anyway.
4. **A slot with a limit.** A slot without a limit would let a dead standby fill the disk of the build node. After 1 GB, roughly 60 days at the measured rate, the primary drops the slot's WAL and the standby has to be cloned again, which takes seconds.
5. **Keycloak lists both servers** and uses the writable one (`targetServerType=primary`). The standby is first in the list on purpose. In normal operation the driver sees that it is read-only and goes on to the primary. After a promotion Keycloak needs no change, and it stays on the promoted server even if the old primary comes back writable.
6. **Promotion is manual**, with the runbook below.
7. **Alerts** when the standby is not connected, is more than 64 MB behind, or cannot be observed, each for 10 minutes. The exporter reads the primary with the replication role, which also has `pg_monitor`.
8. The automatic backup does not change. A standby is not a backup: a wrong delete is copied within milliseconds.

## Why not automatic failover

Two servers cannot tell a dead partner from a broken network. A tool that decides alone needs a third vote.

| Option | Adoption bar (1,000 stars) | What it needs here |
|---|---|---|
| **Standby, manual promotion** (chosen) | PostgreSQL itself | nothing new |
| Patroni | 8,909, MIT, active | etcd or similar with three members, and the primary running under Patroni |
| pg_auto_failover | 1,404, last release 2025-04 | a monitor on a third node, and the primary running under its keeper |
| repmgr | 1,719, active | a witness server for a safe automatic decision |

The cluster has two stable nodes. The ephemeral one goes away without notice and must not hold a vote. The only stable place found for a third vote is a small cloud VM outside the Swarm (2 CPUs, 956 MB memory with about 470 MB available, 4 to 5 ms away). It would need a database network that reaches outside the Swarm, and moving the primary under one of these tools means a restart.

The gain would be small, because the loss of the manager still stops login: Traefik runs there and is the only entry point. Look at this again if the cluster gets a third stable node or a second entry point.

## What still stops login

| Lost | Login |
|---|---|
| The standby | keeps working |
| The build node, with the primary | **stops until someone promotes**, then returns within seconds |
| The manager, with the standby | **stops**: Traefik, the only entry point, runs there |

Replication is asynchronous, so the last changes before a crash can be missing. Synchronous replication would avoid that, but then a slow or dead standby would stop login.

## What stays unfixed

- **One entry point.** All login traffic enters through Traefik on the manager. If that node is lost, login stops, with or without a standby.
- **A real loss of the build node is untested.** The rehearsals killed and froze containers on one host. They did not cover Swarm, the overlay network and the volumes when the real node disappears and returns.
- **Someone has to promote.** Until then login is down.

## Deploy

> **Do not run `cluster-utils deploy stack main-identity`.** A full deploy of that stack restarts the production database and OpenBao, which stops login and secret access for a moment. Their secret and config names contain `CONFIG_VERSION`, so any increase of that number since their last deploy changes both services. On 2026-12-23 the database ran with version 795 and OpenBao with 676, while `.env` was at 796. Use `cluster-utils deploy service main-identity <service>` instead. A guard in the tool is requested in cluster-utils issue 10.

Nothing below restarts `keycloak-db`. Keycloak itself restarts one instance at a time. Note the task ID of `main-identity_keycloak-db` first (`docker service ps`) and compare it after every step. If login fails after step 4, restore the previous address.

1. On the manager, create `secrets/keycloak/postgres_replication_password` (mode 600, `openssl rand -hex 32`, no trailing newline). Store it in OpenBao with `cluster-utils openbao write-secret --path keycloak/postgres-replication --from-json <file>`: use a file, not `--data`, so that the value never appears in a process list.
2. `cluster-utils deploy stack main-identity-replica`. Check that the standby streams: `pg_stat_replication` on the primary shows `keycloak_standby`, state `streaming`.
3. Deploy `prometheus` with `cluster-utils deploy service` (its configuration is immutable, so with a new `CONFIG_VERSION`).
4. `cluster-utils deploy service main-identity keycloak` for the new database address.

## Runbook: promote the standby

Only when the primary is really lost and will not be back soon. If the node answers, repair the primary instead.

1. Look at `docker node ls`, the primary's task, and whether the node answers over SSH. A slow node is not a lost node. **If the node still answers, stop the old container on it first**, because Swarm cannot stop a task on a node it cannot reach, and Keycloak would keep its open connections to the old primary.
2. `docker service scale main-identity_keycloak-db=0`. When the lost node returns, Swarm stops the old primary instead of keeping it.
3. On the manager: `docker exec $(docker ps -q -f name=main-identity-replica_keycloak-db-standby) psql -U keycloak -d keycloak -c 'select pg_promote()'`. The answer must be `t`.
4. If you could not make sure that the old primary is down, restart Keycloak so that no instance keeps a connection to it: `docker service update --force main-identity_keycloak`.
5. Check a login.
6. The backup and the exporter still point at `keycloak-db`, so their alerts fire; that is expected. Open a pull request that sets `POSTGRES_HOST` in `stacks/main/maintenance.yml` and the exporter's address to `keycloak-db-standby`, and `keycloak-db` to `replicas: 0`. Until it is merged, do not deploy `main-identity` or `keycloak-db`: the reviewed file would start the old primary again.

From now on the volume `main-identity-replica_keycloak_db_standby_data` is the live database, and a deploy of `main-identity-replica` restarts it.

## Runbook: way back

Never start the old volume again as a primary: it has a different history. Rebuild the lost side as a standby of the new primary. In a pull request, add a service `keycloak-db-rebuilt` to `stacks/main/identity-replica.yml` as a copy of `keycloak-db-standby`, with these differences:

| Setting | Value |
|---|---|
| network alias | `keycloak-db-rebuilt` |
| `PRIMARY_HOST` | `keycloak-db-standby` |
| `REPLICATION_SLOT` | `keycloak_db_rebuilt` (also in the three alerts) |
| volume | a new one, `keycloak_db_rebuilt_data` |
| placement | `load.tier == heavy` |

Put `keycloak-db-rebuilt` in the place of `keycloak-db` in `KC_DB_URL`. Deploy `main-identity-replica` (login pauses for seconds while the promoted server restarts), then the service `keycloak`, and check a login. The password secret of the primary stays valid, because the promoted server is a copy; if it was changed since, use the current one.

The roles can stay like this. To move the primary back to the build node, use a quiet moment. First check on the current primary that `select replay_lsn = pg_current_wal_lsn() from pg_stat_replication` is `t`. Then scale it to 0, promote the rebuilt server, check a login, and clone the other side again with a new volume. Keep the old volume until the new pair has run for a while.

## Rebuild a standby that lost its slot

Scale `main-identity-replica_keycloak-db-standby` to 0, drop the slot on the primary (`select pg_drop_replication_slot('keycloak_standby')`), remove the volume `main-identity-replica_keycloak_db_standby_data` on the standby's node, and scale to 1. Only do this while `keycloak-db` is the primary: after a promotion that volume is the live database.

## Verification

- `tests/test_keycloak_db_standby.py` and `tests/prometheus/keycloak-db-standby-alerts.test.yml`.
- `scripts/rehearse_postgres_standby.py` runs the real entrypoint against throwaway containers: clone, restart, crash of the primary, promotion, restart of the promoted server, rebuild of the lost side. Run it on the build node.
- Measured on one host with a throwaway Keycloak of the production image that refreshed a session every second:

| Event | Result |
|---|---|
| Primary killed, promoted after 10 s | errors until the promotion, first good answer 0.4 s after it, all 201 sessions kept |
| Primary silent, as after a node loss, promoted after 10 s | first good answer 8 s after the promotion |
| Standby silent | no failed or slow request |
| Old primary back and writable | Keycloak stayed on the promoted server |
| Rebuild from the new primary | 17 s |

### Rollout, 2026-12-24

| Step | Result |
|---|---|
| Standby stack | cloned and streaming within 40 s, 0 bytes behind, 0.01 % CPU, 60 MB memory |
| Primary | same task and same start time after every step; only a configuration reload |
| Keycloak, one instance at a time | longest pause 6 s without a cookie, 7 s and 18 s for browsers tied to an instance |
| Full code login across both nodes | passed in all three combinations |

A promotion of the live standby was not tested.

## Notes for later changes

- `socketTimeout=60` cuts any statement that takes longer, including a schema migration. Remove it from `KC_DB_URL` for a Keycloak upgrade that migrates a large table.
- `keycloak-db` and `keycloak-db-standby` must run the same image. A PostgreSQL major upgrade needs a new clone.
- A planned stop of the standby for more than 10 minutes, or a rebuild, makes the first alert fire.

## Rollback

1. Restore the previous `KC_DB_URL` and deploy the service `keycloak`. Keycloak also starts while the standby's name does not resolve, so this step can wait.
2. `docker stack rm main-identity-replica`.
3. On the primary, drop the slot at once, because without a reader it keeps up to 1 GB of WAL: `select pg_drop_replication_slot('keycloak_standby')`.
4. Optional clean-up on the primary's node: `docker exec -u postgres <container> sh -c 'sed -i "/^host replication keycloak_replicator /d" "$PGDATA/pg_hba.conf"'`, then `alter system reset max_slot_wal_keep_size`, `select pg_reload_conf()`, check that `select count(*) from pg_hba_file_rules where error is not null` is 0, and `drop role keycloak_replicator`.

The primary never restarts.
