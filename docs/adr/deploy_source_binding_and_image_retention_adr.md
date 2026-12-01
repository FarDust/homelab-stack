# Deploys bound to reviewed source, and retention of registry-pinned images

Date: 2026-12-01. Status: accepted. Follows `zero_replica_service_recovery_adr.md`.

## Context

Two defects turned the 2026-12-01 recovery of four 0/1 services into a longer outage and could repeat:

1. **Deploy from unreviewed source.** After PR 165 merged, `git pull --ff-only` in the canonical checkout on the
   manager failed: the checkout held two local commits that were never published and conflicted with `origin/main`.
   The operator script did not stop, and `cluster-utils deploy service` read the stale compose files. Firecrawl
   Playwright ran with 3 replicas, including one on the desktop node, for about 10 minutes, and MinIO stayed on the
   withdrawn image. Nothing in `cluster-utils` compared the deployed files with the reviewed branch.
2. **Pinned images deleted as dangling.** Swarm pulls `repo:tag@sha256:...` by digest, so the local image has a
   repository digest but no tag. Docker's dangling filter (`image prune`, and `system prune` without `-a`) only
   keeps images that have a tag, so a digest-only image is deleted as soon as no container uses it. This was
   observed on the manager: `docker image ls --filter dangling=true --digests` listed 46 images with a registry
   digest, including the running Chainguard MinIO image. Three paths prune on the nodes:
   - `main-maintenance_disk-cleanup`: global, daily `docker system prune -f --filter until=72h`, which reclaimed up
     to 1.41 GB per run on the manager.
   - node-retention: `docker image prune --force`, on the build worker.
   - the legacy host script `docker-safe-prune.sh`: `image prune --filter until=24h`, gated on more than 50 stopped
     containers; 5 were present on 2026-12-01.
   When MinIO and MLflow stopped, their images went with them, and the re-pull failed (withdrawn upstream image,
   private registry without credentials).

## Decision

### Reviewed-source binding for deploys

`cluster-utils` is a nested repository with no remote (`cluster-utils/docs/repository-boundary.md`). The gate
therefore lands there as a signed local commit, reviewed independently and tested on the manager. This repository
records the decision and ships the retention half.

`cluster-utils deploy service` and `deploy stack` call `bind_or_exit` (module
`cluster_utils.commands.deploy_source_binding`) before `.env` changes (`--bump-config`) and before any Swarm call.
It:

1. Runs `git fetch <remote> <branch>` for the reviewed ref. The default is `origin/main`; set
   `CLUSTER_UTILS_REVIEWED_REF` to use another.
2. Binds the compose file, plus every `configs`/`secrets` `file:` entry inside the repository that git tracks. Paths
   built from `${...}` belong to the private repository or the host and are bound by their owner. Untracked secret
   files are never reviewed source.
3. Requires each bound working-tree file to hash (`git hash-object`) to the blob at the fetched commit.

A failed fetch, a git error, an untracked compose file, a bound file missing from the ref, or any difference stops
the deploy with exit 1 and names each file and both hashes. A checkout with unpublished local commits on unrelated
files still deploys the bound files, because only the deployed bytes have to be reviewed. The only bypass is
`--allow-unreviewed-source "<reason>"`. It requires a non-empty reason and prints a BREAK-GLASS line with that
reason into the deploy output.

### Retention of registry-pinned images

The `disk-cleanup` job runs `stacks/main/configs/maintenance/image-retention.sh` every hour in `retain` mode and
once a day in `full` mode. Before any prune, it tags the images that must survive as
`<repo>:retained-<12 hex of digest>`:

- On managers: every image that a service spec references (`repo@sha256`). A manager whose `docker service ls` fails
  exits 1 and prunes nothing.
- On all nodes: the newest `RETAIN_PER_REPO` (3) digest-bearing images of each repository. Workers cannot read
  service specs, so this is their protection.

Retained tags that are no longer wanted are released, and an image still in use keeps its tag until a later run.
`full` mode then runs Docker's own `system prune -f --filter until=72h` and `builder prune -af`. A tagged image is
never dangling, so the tags protect the image from node-retention and `docker-safe-prune` too, without changing
those tools.

## Alternatives

- Merge or reset the canonical checkout before every deploy: rejected. A reset discards unpublished work of other
  lanes, and a merge decides their conflicts for them. Binding the deployed bytes is enough and leaves that work alone.
- Deploy only from a clean, fast-forwarded checkout: rejected. Unrelated pending work would block every deploy.
- Change each prune command to skip digest images: three owners, and one of them (`docker-safe-prune`) is outside the
  repository. A tag is the protection Docker itself honours.
- Never prune digest-bearing images: unbounded growth (29 GB of dangling images on the build worker in November).
- Python implementation: the job runs in `docker:cli`, which has no Python runtime. The script is POSIX `sh`, kept
  small, and tested against a recording fake `docker` (`tests/test_image_retention_script.py`).

## Consequences

- Deploys need network access to GitHub. When it fails, the deploy stops; the break-glass with a reason is the
  documented exit.
- Repositories accumulate up to 3 retained digests per node, plus the spec digests on managers.
- Retained tags appear in `docker image ls`. Removing one by hand makes that image prunable again.
- Workers keep only the newest 3 digests per repository. A worker service pinned to an older digest of a repository
  that has 3 newer local digests can still lose its image while stopped.

## Verification

- `cluster-utils/tests/test_deploy_source_binding.py` (real git origins in tmp): identical checkout binds the
  compose and its tracked config; stale checkout after fetch (the incident), unpublished local commit, uncommitted
  edit, fetch failure, untracked compose and empty break-glass reason all stop; `deploy service` and `deploy stack`
  exit 1 before `.env` or the Swarm are touched.
- `tests/test_image_retention_script.py`: spec digests and the newest per repository are tagged before the prune,
  stale tags are released, an in-use tag does not abort the run, workers skip specs, `retain` never prunes, a
  manager without service listing prunes nothing, and no image or system prune gains `-a`.
- Live after deployment: the deploy output names the bound commit, and the `disk-cleanup` logs show retained tags on
  every node, with the running MinIO and MLflow digests tagged on the manager.

## Rollback

Revert the PR. Retained tags are harmless and can be removed with `docker image rm <repo>:retained-*`.
