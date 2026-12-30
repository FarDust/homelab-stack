# openGym with Keycloak sign-in, and guarded file storage until it supports PostgreSQL

Date: 2026-12-29. Status: accepted for the repository, not deployed. Stack `apps-opengym` (`stacks/apps/opengym.yml`),
[runbook](../runbooks/opengym.md).

## Context

The owner wants an openGym server for workouts, with sign-in through the cluster's Keycloak. He also wants no local
databases on a server that can become corrupt, have no proper backup, or be hard to move between nodes.

What openGym 1.4.7 supports, read in its source and checked in an isolated run:

| Need | Result | Evidence |
| --- | --- | --- |
| Keycloak | Native | `OIDC_*` settings: code flow with PKCE, group gate (`OIDC_ROLE_MAP`), `OIDC_ONLY` |
| PostgreSQL | Not possible without changing openGym | No database driver or setting; everything is JSON files under `DATA_DIR` |
| RustFS (S3) | Not possible as live storage; used for the copies | No S3 client or setting; uploads are files under `DATA_DIR` |

So openGym has no SQLite file, but it does have the same problem: live data in files on one node. **This stage does not
fully meet the owner's goal.** It limits the loss, detects damage and makes a move a tested command. Only the permanent fix
below removes the files.

## Decision

### Sign-in and exposure

- A confidential client `opengym` in the realm `sigilcore`. The groups `opengym` (access) and `opengym-admin` (admin) decide.
  Password sign-up, guests, API tokens and the AI coach are off. No outside provider is configured.
- The keeper asks openGym for its public settings after every start and stops it when sign-up is not closed. A
  wrong variable therefore cannot open the instance.
- The route is `opengym.${LOCAL_DOMAIN}` on the tailnet, HTTPS only, with no public route, tunnel or port. The
  label `traefik.enable` stays `false` until the checks in the runbook pass (`OPENGYM_ROUTE_ENABLED`).
- openGym speaks OIDC itself, so there is no oauth2-proxy in front of it.

### File storage as a temporary exception

The exception ends when openGym can keep its data in PostgreSQL and its uploads in S3. Until then:

- **One writer.** One replica, `stop-first`, a lock on the volume, and an *epoch*: a number that each move raises. A
  volume with an older epoch refuses to start when the keeper can read the store. This is no fence against a node that is only cut
  off from the network: after losing a node, the operator must confirm that it is switched off before the move (`--source-is-off`).
- **No silent empty instance.** openGym starts empty when `db.json` is missing. The keeper refuses a volume without
  its marker; only the `init` command creates one, and it refuses when the store already holds copies.
- **Copies to RustFS.** One minute after a change, at least every 10 minutes, and once more after openGym has
  exited. They are restic snapshots: encrypted, deduplicated and versioned.
- **Damage never replaces a good copy.** Each file is parsed and hashed before it is stored. Damaged data goes in under its own tag
  and is never chosen as the newest good copy. The same holds for valid files that lost data: a profile is gone, a profile's workout file
  (`state-<profile>.json`) is missing, or that file or its list of workouts shrank to less than half since the last good copy. An
  intended loss needs `opengym-keeper accept`. It covers the reported losses, not the exact files, because openGym keeps writing in the
  meantime; a further loss is reported again.
- **The key cannot delete a copy.** Its bucket policy allows deleting only restic's lock files, and the bucket keeps old
  versions. `opengym-ops bootstrap-bucket` proves both at every run.
- **Daily restore check** that restores the newest good copy and compares every hash.
- **Off-site.** The RustFS volume is already in the daily encrypted off-host backup
  ([ADR](node_volume_restic_backup_adr.md)), so off-site copies can be up to 24 hours old.
- **Move.** `opengym-ops move --to <tier>` stops, copies, restores on the target, compares, raises the epoch and deploys. A
  failure before the target is ready starts the old node again. Before the stop it runs the source check of `cluster-utils`, because a
  refused deploy after the stop would leave openGym down. `opengym-ops restore` does the same on one node, for damaged data.
- **Alerts** (`opengym-data` in `alert.rules`): late copy (20 minutes), missing metrics, damage, suspect data, data
  not writable, restore check failed or old, too many copies.

### The keeper is a small Rust program in this repository

The image source and its integration tests live in a private repository. This repository consumes a digest at deployment,
keeping the implementation and registry identifiers outside the public tree. The private release must check the API version,
shutdown budgets and exported metrics against the stack before publication.

The keeper is the first process of the API container, because only the parent process can copy the data *after*
openGym has exited and before the container ends. restic owns encryption, versions and transfer; the keeper only decides
what is good. A cron sidecar cannot make that last copy, and a mounted bucket under live files is not a consistent copy.

This needs a **derived image** (upstream openGym plus restic and the keeper). The repository rules allow a custom image only when it is
approved for the stack. **Merging this pull request records that approval; without it, do not deploy.**

The bucket job uses `rustfs/rc`. It has 205 stars, but it comes from the RustFS project itself (Apache-2.0). MinIO's client images can no longer
be pulled.

## Permanent fix

A change to openGym itself, offered upstream (issue 191) and carried as a small rebased fork per release until accepted:

1. An `api/storage/` module with two interfaces, `DocumentStore` and `BlobStore`. The current files become the first adapter, with
   no change in behaviour.
2. A PostgreSQL adapter: `jsonb` rows with a revision for optimistic locking, an append-only audit table, and an advisory
   lock while the API is a single process. The database is created only with `cluster-utils db create-service-db`.
3. An S3 adapter for uploads. The session secret and the push keys become Swarm secrets.
4. A migration: stop, last copy, import in one transaction, export and compare with the files.
5. One contract test suite that every adapter must pass.

Then the volume, the keeper, the epoch and this exception go away, and a move is only a reschedule. If upstream ships SQLite
first, do not adopt it here: it would be the local database the owner wants to avoid. Upstream asks for a contributor agreement,
which the owner must accept himself.

## Alternatives

- **Wait for PostgreSQL support.** Meets the goal from the first day, but gives no server now. Still open to the owner.
- **NFS or a mounted bucket.** The files would move with the service, but the rename and `fsync` guarantees that openGym relies on
  would not hold.
- **Only the nightly volume backup.** Up to 24 hours of lost workouts, and no check of the content.
- **Patch the image in passing.** A hidden fork without tests or an upgrade path.

## Consequences

- Losing the node loses at most the changes since the last copy: about a minute after a change, 10 minutes at worst while
  the store answers. While RustFS is down there are no new copies, and the alert fires.
- RustFS is one instance on one node. If it shares the node with openGym, a lost disk takes both, and only the off-site copy
  remains.
- An openGym upgrade means a new derived image and a run of the end-to-end test. There is no automatic rollback of the API, because
  an older version must not open newer data.
- Post-quantum: restic encrypts with AES-256, which is acceptable. TLS and the Keycloak tokens have no post-quantum option here.
- The web client asks GitHub for the newest openGym version from the user's browser. The server itself has no
  telemetry according to upstream's FAQ.

## Verification

- `tests/test_opengym_stack.py`, `tests/prometheus/opengym-alerts.test.yml`, `tools/opengym-ops/tests` and the keeper's unit tests.
- The private integration suite runs the real images with RustFS, a throwaway Keycloak and invented people: sign-in, a
  refused outsider, a workout, restart, kill, a store outage, a missing and an emptied workout file, a damaged file, recovery, a second volume.
- `tools/opengym-ops/drill/run.py` runs the real stack file, the real `opengym-ops` commands and the real `cluster-utils deploy stack` on a
  throwaway Swarm of two nodes. Two things differ from the manager: the keeper image has no digest, and `origin` is a local copy of the
  repository. The single-service deploys of Prometheus and Gatus are not part of it.

Measured on 2026-12-29 with about 1 MB of data, both drill nodes on one machine that was busy with other work. The first drill, on 2026-12-29
with plain `docker stack deploy` in place of `cluster-utils`, had openGym unavailable for 56 s and 72 s:

| Step | Time |
| --- | --- |
| Workout saved until its copy is in the store | 67 s |
| Move to the other node: openGym not available | 139 s |
| Move back: openGym not available | 78 s |
| Damaged data restored on the same node: openGym not available | 52 s |
| Node lost: from the command until openGym answers on the other node | 75 s, plus the time to notice the loss |

The drills found three defects that no unit test had shown. A lost node keeps its last task as "running" in Swarm, so the
move never ended. Swarm can delete a stopped task between two questions about it, which ended a move with an error. Swarm also drops the
mode of a tmpfs, so a read-only web container could not start; the web service therefore has a writable container filesystem, without
data in it.

Before go-live: the same move between two real machines, and a sign-in with a browser. Both are steps of the runbook.
