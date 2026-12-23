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

### Reviewed-source binding for deploys (`cluster-utils` 0.3.0)

`cluster-utils` is a nested repository with no remote (`cluster-utils/docs/repository-boundary.md`). The gate
therefore lands there as a signed local commit, reviewed independently and tested on the manager. This repository
records the decision and ships the retention half.

`deploy service` and `deploy stack` call `bind_or_exit` (module `cluster_utils.commands.deploy_source_binding`)
before `.env` changes (`--bump-config`) and before any Swarm call. A missing compose file fails inside the gate; it
never skips it. The gate:

1. **Fetches the reviewed ref with an explicit refspec**, `+refs/heads/<branch>:refs/remotes/<remote>/<branch>`, so
   a remote whose fetch refspec does not map the branch cannot leave a stale ref behind.
   - The ref is `origin/main` by default. `CLUSTER_UTILS_REVIEWED_REF` can override it, but only with
     `<configured remote>/<branch>`, and the override is printed.
   - The remote URL is printed with the bound commit.
2. **Binds the compose file and everything `docker stack deploy` reads locally:** top-level `configs` and `secrets`
   `file:` entries, service `env_file`, and `extends.file`.
   - Top-level `include:` is refused.
   - Paths built from `${...}` (private repository, host) are reported as not bound, and their owner binds them.
3. **Applies these rules to each file:**
   - Tracked files must hash with `git hash-object --no-filters`, i.e. on their raw bytes, to the blob at the fetched
     commit.
   - Files inside a submodule must equal the blob at the submodule commit that the reviewed ref's gitlink records.
   - Git-ignored files (secrets, generated material) are reported as not bound.
   - A file that is untracked but not ignored, a file that is referenced but missing, and a path that resolves outside
     the checkout (`..` or a symlink) are refused.

Every refusal exits 1 and names each file with both hashes. The `.env` and every Swarm call are untouched. A checkout
with unpublished local commits on unrelated files still deploys the bound files, because only the deployed bytes have
to be reviewed. The only bypass is `--allow-unreviewed-source "<reason>"`. It requires a non-empty reason and prints
a BREAK-GLASS line with that reason into the deploy output.

### Retention of registry-pinned images

The `disk-cleanup` job runs `stacks/main/configs/maintenance/image-retention.sh` every hour in `retain` mode (tag
only) and once a day in `full` mode. In both modes it first tags the images that must survive as
`<repo>:retained-<12 hex of digest>`:

- **On managers** (`docker info` reports `Swarm.ControlAvailable=true`): the image of every service spec and of its
  previous spec, so rollback stays possible.
- **On all nodes:** the newest `RETAIN_PER_REPO` (3) digest-bearing images of each repository. Workers cannot read
  service specs, so this is their protection.

If any part of building the keep set fails, the run stops before anything is released or pruned: `docker info`,
`service ls` or `service inspect` on a manager, or a single `docker tag`.

`full` mode first reads node-retention's `verify-images` answer from the node's textfile directory. When the file exists
and the answer is not a fresh 1, it stops with exit 1 before any release or prune (issue 123,
[node_disk_retention_adr.md](node_disk_retention_adr.md), amendment 0.17.0). It then does two more things:

- It releases retained tags that are no longer wanted, but only for images older than `RELEASE_AFTER_HOURS` (72),
  the same age rule the prune applies.
- It runs Docker's own `system prune -f --filter until=72h` and `builder prune -af`. Both run even if one fails, and
  the job reports the failure.

A tagged image is never dangling, so the tags also protect the image from node-retention and `docker-safe-prune`,
without changing those tools.

## Alternatives

- Merge or reset the canonical checkout before every deploy: rejected. A reset discards unpublished work of other
  lanes, and a merge decides their conflicts for them. Binding the deployed bytes is enough and leaves that work alone.
- Deploy only from a clean, fast-forwarded checkout: rejected. Unrelated pending work would block every deploy.
- Change each prune command to skip digest images: three owners, and one of them (`docker-safe-prune`) is outside the
  repository. A tag is the protection Docker itself honours.
- Never prune digest-bearing images: unbounded growth (29 GB of dangling images on the build worker in November).
- Python implementation: the job runs in `docker:cli`, which has no Python runtime. The script is POSIX `sh`, kept
  small, tested against a recording fake `docker`, and run once under busybox
  (`tests/test_image_retention_script.py`).

## Consequences

- **What the gate does not bind:** values interpolated from the untracked `.env` or the environment (image
  references, `CONFIG_VERSION`, domains) are not reviewed source. The gate covers files only, and `.env` stays
  operator state.
- **Remote URLs** are printed without userinfo, so a token in `origin` never reaches deploy output or ledgers.
- **Deploys need network access to GitHub.** When it fails, the deploy stops; the break-glass with a reason is the
  documented exit.
- **The first dry scan** of all 58 stacks in the canonical checkout (2026-12-01) bound 54 and refused 4:
  - `stacks/apps/decision-inbox.yml` and `stacks/main/trust-agent.yml`: unpublished local commits of other lanes.
    Their owners must publish or merge them.
  - `stacks/hobby/iot.yml`: it references `../configs/...`, which does not exist; the files live under
    `stacks/hobby/configs`.
  - `stacks/security/dns.yml`: its pihole secret file is missing.

  The last two would fail at deploy anyway, and both are follow-ups.
- **Disk:** repositories keep up to 3 retained digests per node, plus spec and previous-spec digests on managers.
  There is no size cap. Large images (CUDA, vLLM) count fully, and the disk alerts on each node remain the guard.
- **Manual changes:** retained tags appear in `docker image ls`. Removing one by hand makes that image prunable again.
- **Workers:** they keep only the newest 3 digests per repository. A worker service pinned to an older digest of a
  repository that has 3 newer local digests can still lose its image while stopped.
- **Rollout:** the script is a Swarm config named with `CONFIG_VERSION`. Every change to it needs
  `cluster-utils deploy service disk-cleanup --bump-config` (or a stack deploy with a bumped version).
- **Image store dependency:** the dangling behaviour described above is that of the classic (graph driver) image
  store, which the nodes run. Re-check it if the nodes move to the containerd image store.

## Verification

- **cluster-utils** (`tests/test_deploy_source_binding.py` in the nested `cluster-utils` repository, which is not
  part of this repository; the deploy test run on the manager is recorded in the PR). The cases
  use real git origins in tmp:
  - bind: the compose file and its tracked config; `env_file` and `extends`; files in submodules, pinned to the
    gitlink.
  - refuse: a stale checkout after fetch (the incident), a remote refspec that does not map the branch, an
    unpublished local commit, an uncommitted edit, a fetch failure, untracked unignored files, `include:`, a symlink
    out of the checkout, an untracked compose file, malformed or unknown reviewed refs, a missing compose file, and an
    empty break-glass reason.
  - placement: `deploy service` and `deploy stack` exit 1 before `.env`, the Docker client or Swarm verification is
    touched.
  - CLI: the flag is wired, and break-glass reaches the deploy.
- **This repository** (`tests/test_image_retention_script.py`): spec and previous-spec digests, including registries
  with ports and tagless specs, are tagged before the prune; the newest per repository are kept; only old stale tags
  are released; an in-use tag does not abort; workers skip specs; `retain` neither releases nor prunes; failures of
  `info`, `service ls`, `service inspect` or `tag` stop before any release or prune; a failed system prune still runs
  the builder prune; and the script runs under busybox.
- **Live after deployment:** the deploy output names the bound commit, and the `disk-cleanup` logs show retained tags
  on every node, with the running MinIO and MLflow digests tagged on the manager.

## Rollback

Revert the PR and the cluster-utils commit. Retained tags are harmless and can be removed with
`docker image rm <repo>:retained-*`.
