# ADR: Standing disk retention policy for the CI/build worker

Date: 2026-11-13 10:20 UTC

## Context

The build worker (6 cores, 31 GiB RAM) runs CI jobs, game servers and Swarm services. Its root filesystem is an SSD logical volume that also holds the CI scratch, tool caches and `/tmp`; Docker data is on a separate volume. On 2026-11-13 09:23 UTC `/` was 93 % full with 5.8 GiB free, which stalls jobs and the Docker daemon's own writes. The owner's decision (2026-11-13): CI caches are not something to ask about; when they exceed a reasonable size they are pruned, as a standing rule.

Measured on 2026-11-13 (read-only first):

| Area | Size | Finding |
|---|---|---|
| `~/ci-agent-skills` | 3.3 GiB | 4,150 entries of CI job logs, Dockerfiles, review worktrees and archives; newest 7 days old, 3,929 entries older than 14 days |
| `~/.cache` (uv, pre-commit, Playwright, go-build) | 3.1 GiB | uv is hardlink-heavy: summing file sizes gives 8 GiB, real use 5 GiB |
| `~/.npm` | 1.2 GiB | `_cacache` 0.7 GiB, `_npx` 0.5 GiB |
| `/tmp` | at least 7.5 GiB (ten largest entries) | `node-compile-cache` 2.6 GiB written continuously, `tsx` cache, job leftovers |
| `~/ci-fallback` evidence | about 4 GiB | eight `dashboard-*` evidence directories (0.4-0.7 GiB each) last read at 02:12 UTC, so inside the 24 h window |
| `/dev/shm/agent-jobs` | 4.4 GiB | tmpfs (RAM): 12 directories of dead jobs, some with root-owned files from containers |
| Docker images | 88 GiB (33 GiB reclaimable) | on the Docker volume, not on `/` |

Two measurement pitfalls found while building the tool: following a symlink or listing a directory refreshes its atime, so a scan that counts them makes every path look in use; and the worker's own working directory sits at the parent of its scratch, so "a process holds a path that overlaps" must mean *inside* the candidate, not above it.

## Decision

Retention is a typed tool, `tools/node-retention` (uv, Python 3.13, pydantic-settings, Typer, Rich), with `plan` (dry run), `apply` and `guard` commands.

Candidate-tree size and idle observations must be complete: if a discovered entry cannot be inspected or listed, return a typed `IncompleteTreeError` instead of silently reporting a partial size or older access time. Since 0.14.5 an entry that disappears between the listing and its stat (or a subdirectory that disappears before it is listed) is evidence of activity, not an incomplete observation: it raises `TreeChangedError` and the tree counts as in use. Either way that one tree is kept for the run and the plan goes on with the other candidates (before 0.14.5 planning failed without producing a plan); a tree that changes during the removal checks is skipped as used, and any other apply-time failure marks that candidate failed and does not delete it. See "Trees that change while they are read (0.14.5)". Stale-file pruning completes its scan before removing any entry, then refreshes process references and rechecks each candidate inode, link count and timestamps immediately before unlink; a later removal failure records a failed operation with the completed paths and their estimated allocated bytes, although earlier removals cannot be undone. A process crash before the manifest update can still lose that partial record. The per-file process scans add overhead. A complete traversal and each use check are still point-in-time observations, not an exclusive lease against changes between checking and unlinking. Version 0.8.0 implements this rule; it does not by itself establish source provenance or authorize restarting a held retention timer.

Mapped paths preserve undecodable filesystem bytes using surrogate escapes. An inaccessible process cwd, executable, descriptor set or mapping is unknown, not an empty reference set; the process scanner raises a typed error and retention fails closed. This does not prove that the observer has visibility into every process namespace. A host-scoped authorized observation and namespace coverage remain necessary before production adoption. Short-lived process disappearance can be skipped. A missing cwd or executable on a verified kernel thread or zombie is expected; the scanner still inspects its remaining references and rechecks its identity. Unknown process state fails closed; later opens and namespace changes remain outside the point-in-time scan.

The read-only `inspect-handles` diagnostic interprets lsof exit 1 with no output as unknown whenever stderr contains any warning or namespace completeness is not independently established. It reports observed references as in use, and returns a nonzero status for both in-use and unknown. The current CLI has no trusted namespace-coverage authority and therefore cannot return a clear result for an empty scan; the injectable application port exists for a future authorized verifier. It is not a deletion authorization and is not a replacement for complete process, mount and provenance checks.

Thresholds (all `NODE_RETENTION_*` settings):

- `/` free space floor: 8 GiB. Tool caches (`~/.cache`, `~/.npm`, `/tmp` caches, CI uv/npm caches) stay under 6 GiB.
- Never touch anything read or written in the last 24 hours (`idle_hours`), or held open by a process (file descriptors and working directories under the candidate), or bind-mounted into a container (a mount source at or below the candidate).
- CI evidence (`dashboard-*`, `*-evidence`, `*.bundle`, `er-release-*`, `jra/*evidence*`): removed after 14 days. CI scratch roots (`~/ci-agent-skills`): children removed after 14 days. CI git-archive tarballs: 7 days. `/tmp` entries owned by the CI user: 7 days idle.
- `/dev/shm/agent-jobs` (RAM): a directory named `<UTC stamp>-<pid>` goes once the pid is dead and one hour has passed since its last use; every other tree follows the four rules of the section "Tmpfs job trees" below (supersedes the former single 24 h rule).
- Tool caches are pruned only when over the 6 GiB budget or when `/` is under its floor. Independent content-addressed caches (`/tmp/node-compile-cache`, tsx, npm `_cacache`, go-build) are pruned file by file, for singly linked files not read or written in 24 h; whole-directory caches (uv, pre-commit, Playwright, `_npx`) are pruned oldest first as units, never a unit used in the last 24 h.
- Docker: dangling images (no container references them) and build cache older than 7 days through Docker's own prune commands. Volumes are never pruned by this tool.
- Running jobs: every job of the node ledger (`~/ci-fallback/ledger.jsonl`) whose last row is not `end` or `refused` and whose pid is alive or unknown protects the paths it names (`where_fs`, `where`, `workdir`), both the tree that contains them and the tree below them. A job path at or above a deletion root (`/tmp`, the home directory) names an area rather than scratch and protects nothing by itself. The ledger is read, never locked.
- Fail closed: a missing or unreadable ledger, or a malformed row (other than a final row still being appended or an old row, see "Tmpfs job trees"), stops the plan before any candidate exists; during `apply` it fails each remaining entry. The run is reported as failed in the metrics.
- Path safety: a candidate lies strictly below a configured root (or is a configured cache unit), contains no `..`, and no ancestor is a symlink (`realpath` of the parent equals the parent); a file-by-file cache unit must not be a symlink itself. A tree that holds a mount point (`/proc/self/mountinfo`) or a Unix socket (tmux, ssh-agent, .NET diagnostics: their holders are invisible in `/proc/<pid>/fd`) is never removed. Roots under `/bin`, `/boot`, `/etc`, `/lib`, `/proc`, `/run`, `/sbin`, `/sys`, `/usr`, `/var/lib`, `/dev` (other than `/dev/shm`) or `/` itself are rejected at configuration time.
- Protected images: `protected_image_refs` maps an image reference to its expected id (generic and empty by default; the node's private settings supply the real mapping, for example a CI cleanup helper that the recorder end-to-end runner starts with `--pull=never`, where a pruned image makes every cleanup fail and leaks root-owned scratch). `plan` and `apply` verify every reference before any image prune, and `apply` verifies again just before the prune. A reference that is missing or resolves to another id refuses the image prune, prints the reference, expected id and observed id, ends `plan` and `apply` with exit 1, and records the run as failed (manifest `protected_image_violations`, ledger `exit=1`, run metric). A lookup that fails for any other reason (daemon error, empty or malformed answer) raises `ImageLookupError` and aborts the run in `plan`, at the start of `apply` and in the per-entry recheck alike: the run ends failed (ledger `exit=1`, run metric) and the error reaches the caller, since an unknown image state is never read as intact. A docker timeout or a missing binary counts as a lookup failure too. The `start` ledger row is written before the first check, so an abort always leaves a `start` and a failed `end` row. An expected id must match `sha256:<64 hex>` (validated when the settings load), and an empty observed id is an error, so an empty answer can never equal an expected id. `verify-images` is the same check as a command so that any other image-pruning script on the node can gate on it. The Docker adapter refuses every argument list that contains `prune` (image, builder, system, container, volume or network) together with `--all` or `--volumes` (with or without `=value`) or any short-flag cluster containing `a` (`-a`, `-af`, `-fa`, `-a=true`); only dangling images and aged build cache are pruned. The legacy node script `docker-safe-prune.sh` (`image prune --filter until=24h`, no `-a`) is not part of this repository: it must call `verify-images` before pruning and must never gain `-a`. Tests: `tools/node-retention/tests/test_protected_images.py`.
- Checked exception, `stacks/main/maintenance.yml`: its scheduled job runs `docker system prune -f --filter until=72h` and `docker builder prune -af`. Neither can remove a tagged protected image: `system prune` without `-a` removes only dangling images, and `builder prune -a` removes build cache, not images. Since 2026-12-23 the job also reads the `verify-images` answer (issue 123, amendment 0.17.0) before it releases or prunes anything, so a drifted protected image stops both prune paths. Adding `-a` to the system prune, or `docker image prune -a`, would break the protection; tests in both places reject it.
- Protected without exception: `journey-rollback`, `jt-dumps`, the job ledger, Pterodactyl data, Olympus staging, the CI queue's `queue-archives`, everything the policy does not name. Unidentified paths are never candidates.

Mechanics:

- `apply` writes the manifest (path, size, age, reason, category) to the state directory **before** the first deletion, re-checks path safety (re-reading the ledger), recency, sockets, open files (descriptors, cwd, executable and memory-mapped files) and container mounts immediately before each delete, verifies the path is gone afterwards, and falls back to a one-shot helper container for root-owned leftovers (job containers create them), verifying again. Each entry ends `deleted`, `skipped-*` or `failed`.
- A ledger row `who=retention` (start and end, with freed bytes, free space before and after and the manifest path) goes to `~/ci-fallback/ledger.jsonl`. The ledger informs; it is not a lock.
- Metrics go to the node_exporter textfile collector in two files: `node_retention.prom` (`node_retention_root_free_bytes`, `..._floor_bytes`, `..._last_check_timestamp_seconds`), rewritten by every guard and apply, and `node_retention_run.prom` (`..._last_run_*`, `..._last_planned_bytes`), written only by a prune run, including one that aborts. Keeping them apart stops the 10-minute guard from erasing the result of the last prune, which made `NodeRetentionRunFailed` unable to stay firing. The collector directory is root-owned, so the publisher writes through the same helper-container route other node jobs use.
- Two systemd user timers: `node-retention-guard` every 10 minutes (publishes the metric and runs `apply` when `/` is under the floor) and `node-retention-apply` every 6 hours. Alerts: `NodeRootFreeBelowRetentionFloor` (under the floor for an hour although the guard prunes), `NodeRetentionStale` (no check for an hour), `NodeRetentionRunFailed`.

## First run, 2026-11-13

Free space on `/`: 4.9 GiB before, 9.0 GiB after (the floor is met). Freed per category as the manifest records it: CI scratch 5.65 GiB (3,917 entries; shared hardlinks inflate the sum, the net gain on `/` was about 4.1 GiB), tool-cache stale files 0.83 GiB, whole tool caches 0.82 GiB, tarballs 0.08 GiB, `/tmp` leftovers 0.05 GiB, Docker dangling images 2.05 GiB (Docker volume, not `/`). Evidence directories freed nothing yet: the eight large ones were read at 02:12 UTC and become eligible after the 24 h window. Twelve dead `/dev/shm` job directories and twelve CI scratch entries failed on root-owned files; the helper-container fallback was added and the cleanup rerun.

## Dangling Docker volumes (numbers and a proposed rule; nothing deleted)

At 09:30 UTC Docker listed 1,816 volumes with no container (156 GB). Sizes through `docker system df -v`, contents sampled read-only through a helper container mounting the volume directory read-only:

- 1,726 are anonymous (64-hex names): 34.5 GB. 73 of them hold more than 100 MB (22.7 GB). All 80 sampled non-empty ones are PostgreSQL data directories (`PG_VERSION`, `base`, `global`: 23.1 GB, up to 0.8 GB each), from throwaway test databases of removed job containers; 17 sampled ones were empty. None looks like node_modules or an npm cache.
- 80 are named: 118.8 GB. They are not regenerable scratch: Rust `target` caches (32.5, 11.2 and 10.9 GB), a Netdata metadata backup (11.6 GB), RAGFlow data (9.7 GB), the Minecraft Advanced Backups history (9.0 GB), a mod-purge pilot, Loki data, whisper models and Android and Flutter toolchains.

Proposed rule, for a separate decision because a volume can hold data: never prune named volumes; prune an anonymous volume only when it is unreferenced by any container, running or stopped, is at least 7 days old, and is either empty or a PostgreSQL data directory whose only databases are the template ones or which no service of the stack uses; write the manifest with the inventory first. The empty anonymous volumes (about half by count, no bytes) are safe under any rule and a first batch.

## Independent review, 2026-11-13 (tool 0.2.0)

The first version (0.1.0) was reviewed as dangerous code after its first run. It did not read the job ledger at all, so a running job whose scratch had not been written for the idle window (for example `/tmp/jt-*` trees, or `/dev/shm/agent-jobs/<who>-<name>` directories whose names carry no pid) was protected only by the idle and open-file checks; it followed a symlinked root or ancestor; `rmtree` and the root helper would cross a mount point inside a candidate; trees holding a live Unix socket were removable (a `.NET` diagnostic socket of a running process sat in `/tmp`, two days from the 7-day gate); memory-mapped and executable files were not counted as open; and the guard overwrote the run metrics every 10 minutes. The dry run on the node at review time proposed only the `/tmp/node-compile-cache` stale files and Docker's dangling images and build cache, nothing protected, so the apply timer stayed enabled while 0.2.0 was prepared. Each case has a regression test in `tools/node-retention/tests/test_safety.py`.

## Alternatives

- **`docker system prune` or `docker volume prune`.** Rejected: prunes named volumes of scaled-to-zero services and removes rollback images.
- **Rely on today's flags alone (`image prune` without `-a` keeps tagged images).** Rejected: nothing would stop a later `-a`, a retag that leaves the id dangling or a manual `docker rmi`; the guard compares the id, so drift is a failure instead of a silent later outage.
- **`tmpreaper` or a `find -atime` cron.** Rejected: no manifest, no open-file or mount check, no ledger or metric, and hardlinked caches are miscounted.
- **A lock to keep jobs away while pruning.** Rejected by the owner's rule: agents run in parallel, and the idle window plus the open-file check give the same protection without queueing.
- **Counting directory and symlink atime as use.** Rejected: the scan itself refreshes them.

## Consequences

- The policy cannot free more than the identified, aged categories hold. If `/` stays under the floor, the alert fires and the manifest names what is left; the next lever is moving job scratch to tmpfs or another volume, not a lower floor.
- A cache used continuously by a running job is never removed whole, so budget pressure is relieved file by file first.
- Evidence removal after 14 days does not check that the PR is merged (the node has no GitHub credentials); evidence posted on the PR is the durable copy.

## Verification

- Unit tests with in-memory ports (`tests/test_policy.py`, `tests/test_safety.py`: unreadable ledger before and during a run, running-job paths in both directions, a job that starts after the plan, symlinked roots and units, mount points, sockets, a file read mid-run, forbidden roots, an aborted run's metric), plus filesystem tests on Linux (real sockets, mountinfo parsing, `realpath`, the JSONL ledger's fail-closed parsing): thresholds, the 24 h and 14 day gates, open-file, parent-directory and mount handling, protected paths, manifest-before-delete ordering, root-helper fallback and a failed helper, the ledger row and the metric text.
- First `plan` reviewed against the protected set before `apply`; `df -h /` before and after recorded above.
- `promtool test rules` covers the three retention alerts.

## Tmpfs job trees (2026-11-19, owner lira, review 2026-11-26)

### Context

On 2026-11-18 21:10 UTC `/dev/shm/agent-jobs` held 10.7 GB and swap free fell to 0.68 GB with no swapping, although the CI gate has an end hook that collects trees. The hook (`lanes_gc_hook` in `gate-lib.sh`) only removes superseded head trees of the lane of the job that ends, so trees of lanes that finish stay in RAM for good: about 5.2 GB were idle trees of finished lanes (`fix179`, `gpx173-*`, `jra-rel0570`), some five days old. A manual cleanup freed 6 GB; it was a workaround. The standing collector that should have caught the rest, `node-retention apply` every six hours, had been failing since 2026-11-13 12:21 UTC: three rows of the job ledger written by the former Bash writer (`"tree_mb":,`, a `du` failure) are not JSON, and the fail-closed rule stopped every plan. Root disk, caches and tmpfs retention were all down for five days.

### Decision

Two changes, both in this tool (the gate has no repository of its own and calls the tool):

1. Rules for every tree below `shm_jobs_root`, evaluated by `application/shm_trees.py`; a tree that a process holds (descriptor, cwd, mapped file), that a container mounts, that a running ledger job names, or that holds a socket is never a candidate, as for every other category:
   - pid-named directories: removed one hour after the pid died (unchanged);
   - any tree untouched for `shm_idle_hours` (24 h): removed whatever its lane does;
   - any tree untouched for `shm_idle_minutes` (120 min): removed when its lane (longest ledger `who` that prefixes the tree name) has no job running or deferred; a tree no ledger lane owns is kept like an active lane until the 24 h ceiling; a job counts while the last row of its id is not `end`/`refused` and its pid is alive; note rows never end a job;
   - cap: when the directory exceeds `shm_cap_gib` (8 GiB) after those removals, the oldest trees idle for at least `shm_cap_min_idle_minutes` (10 min) go first until it fits, trees whose lane has no running job before trees of active or unknown lanes.
2. Ledger tolerance: a malformed row is skipped when its own `ts` is older than `ledger_malformed_tolerance_hours` (48 h), because an old row cannot describe a running job (superseded: age alone is no proof, see amendment 0.17.0); the run prints the skipped line numbers. A recent row, or one without a readable `ts`, still fails closed. The ledger file is append-only and is not edited.

Entry points: `node-retention shm-gc [--dry-run] [--json]` plans and applies only the tmpfs rules; the gate's end hook runs it after every job (detached, bounded), and `node-retention guard` runs it on every 10-minute timer tick (no new timer: the existing guard unit covers it). `apply` includes the same rules in its six-hourly run. Every run that removes trees writes the manifest to the state directory before deleting and one ledger note row (`kind: tree-gc`, `gc_removed` with tree, MB, age and reason, `manifest`) so lanes read what disappeared and why. Thresholds are `NODE_RETENTION_SHM_*` settings (`deploy/node-retention.env.example`).

### Alternatives

- Extend the gate hook in Bash to scan all lanes: rejected; the tool already owns the process, mount and ledger checks, has tests and a manifest, and the language policy keeps new logic out of Bash.
- A lock or serial queue around tree removal: rejected by the standing rule; the ledger and measured use decide, nothing blocks another process.
- Drop fail-closed for the ledger: rejected; only rows too old to matter are tolerated.
- A separate timer for tmpfs: unnecessary; the guard already runs every 10 minutes and fails the unit when tmpfs collection fails.

### Consequences

A tree of a lane that runs continuously survives until 24 h idle unless the cap needs it, so an active lane keeps its current trees; a finished lane releases its RAM within two hours and a ten-minute tick. The collector costs one directory walk of the tmpfs trees per tick (idle I/O class, tmpfs). A long job whose tree is idle for ten minutes and whose lane is running can be evicted by the cap only when the directory is over 8 GiB and the job is not named in the ledger or holding the tree open; rollback is to raise `NODE_RETENTION_SHM_CAP_GIB` or revert the version.

### Verification

`tests/test_shm_trees.py` covers each rule, the in-use guards, the cap order, the fail-closed ledger, the ledger note and the dry run; live proof on frost-fang is recorded in `Learnings/frost-fang gate tree collector for finished lanes 2026-11-19.md` of the agent memory vault.

## uv cached environments (2026-11-19, owner lira, review 2026-11-26)

### Context

On 2026-11-19 00:16 UTC frost-fang `/` (vg0-root, 79 GB) had 4.7 GB free against the 8 GiB floor. The guard ran and reported nothing on `/` left to prune: the two uv caches (`~/ci-fallback/uv-cache` 8.6 GB, `~/.cache/uv` 4.0 GB) are cache units judged as a whole, and both are written every hour, so they never pass the 24 h gate. Measured inside them: `environments-v2` held 6.1 GB and 1.2 GB of cached ephemeral environments (109 and 27 entries, created by `uv run --script`, `--with` and `uvx`), while `archive-v0` held 2.4 and 2.8 GB. Four uv versions (0.7.13 on the host, 0.11.7, 0.12.5 and 0.13.7 from jobs) write the same cache.

### Decision

List each cache's `environments-v2` directory in `cache_roots`, so every environment is its own least-recently-used tool cache under the existing rules: pruned only when the floor or the budget needs it, only after 24 h without a write or read, never while a process holds it. The planner counts a unit nested in another unit once (the budget is not inflated by the environments inside their cache) and never chooses both a unit and a unit nested in it: the environments, being older, go first and the cache that holds `archive-v0` is skipped with the reason `nested with a cache unit already chosen`.

### Alternatives

- `uv cache prune`: it removes every cache bucket the running uv version does not know, including the newer buckets of other versions on the same cache (`simple-v27`, `wheels-v7`), and the archives only they reference; with four writer versions that forces heavy re-downloads. Kept for a single-version cache.
- Delete the whole cache when the floor is violated: discards `archive-v0`, which is the expensive part.

### Consequences

Removing an environment costs the next `uv run` of that script a rebuild from `archive-v0` (links or copies, no download). Environments in use within 24 h stay. The version drift that multiplies buckets is a separate finding for the gate owner.

### Verification

`tests/test_policy.py::test_idle_uv_environments_inside_an_active_cache_are_pruned_one_by_one` and `::test_idle_cache_and_its_nested_environments_are_not_both_candidates`; live numbers in `Learnings/frost-fang root disk 94 percent 2026-11-19 uv environments and rclone cache.md` of the agent memory vault.

## Root floor on its own device (2026-11-25, owner lira, review 2026-12-09)

### Context

On 2026-11-25 12:45 UTC frost-fang `/` (80 GB) had 4,996 MB free against the 8 GiB floor, and it had been under the floor for at least 12 days. Every `apply` run reported about 0 freed bytes. The plan of 12:49 UTC showed why: its only candidates were Docker dangling images (29 GB) and build cache (2.7 GB), which live on a separate Docker volume, and stale files of `/tmp/node-compile-cache`, which lives on a separate `/tmp` volume. Deleting them frees nothing on `/`. Meanwhile `~/ci-fallback` held 27.4 GB on `/`: 384 direct child dirs (checkouts, run scratch, release rehearsals) were not judged by any rule, because only evidence globs and `ci_scratch_roots` children were; 11.8 GB of them belong to jobs whose ledger rows all ended 1 to 14 days ago. The planner had already excluded `/dev/shm` by path prefix, but nothing else was checked by device. In the same incident tmpfs trees stayed in RAM because every job ran as `who=unspecified` and a deferred job of that shared lane counted as activity (Learning `frost-fang SwapFree 22 MB CI deferrals 2026-11-25 hand-made tmpfs checkouts never swept` of the agent memory vault).

### Decision

1. A candidate counts toward the floor only when it is on the floor's filesystem: `st_dev` of the path equals `st_dev` of `root_mount`; Docker candidates count only when `DockerRootDir` is on it. The tool-cache step keeps two needs (budget, any device; floor, `/` only) and stops taking off-`/` caches once the budget holds. The plan reports `root_reclaimable_bytes`, and `floor_unmet_reason` when the floor stays violated after every rule.
2. Step-down: while `/` stays under its floor after the normal rules, each direct child dir of `ci_job_roots` (`~/ci-fallback`, `~/ci-fallback/jra`) and `ci_scratch_roots` becomes a `ci-job-ended` candidate at the first step gate of `floor_step_days` (3 days, then 1 day; only steps below the 14-day base gates apply) when the job ledger names a path at or below it, every job id naming it ended (`end`/`refused`) longer ago than the step, its newest write is older than the step and it was not read for the idle window, it lies on `/`, and it is not tied to an open PR. The usual gate still applies (protected globs, running ledger jobs above or below it, open files, container mounts, sockets, mount points). Configured roots, caches and the names in `ci_job_keep_names` (`tools`, `slots`, `bin`, `evidence`, `jra`) are never job dirs. Oldest dirs go first and the step stops as soon as the shortfall is covered.
3. Open PRs: a PR number in the dir name or in the `what` of a job naming it ties the dir to that PR. The node has no GitHub credentials, so the numbers come from `open_prs_file` (a JSON list written by a GitHub-capable job, valid for `open_prs_max_age_hours`). Missing, stale or malformed means unknown, and every PR-tied dir is then kept.
4. Dirs the ledger never names (owner unknown, for example `jra-restore-synthetic-c8d` or `bridge-cold-*`) are never step-down candidates; they stay listed in the plan's skipped set for their owners.
5. tmpfs trees: a `deferred` row no longer makes a lane active (a waiting job holds no tree), the placeholder lane `unspecified` owns nothing, and a tree with a gate `.agent-job` record whose creator pid is gone goes after `shm_dead_idle_hours` idle. The record is read with `O_NOATIME`, so the scan does not count as a use.

### Alternatives

- Lower the floor: rejected; it hides a 12-day failure and does not free a byte.
- Count Docker on `/` anyway and move Docker back: rejected; the separate volume is deliberate.
- Delete every `~/ci-fallback` child older than 3 days by mtime: rejected; it would remove dirs whose owner is unknown and dirs of open PRs.
- Query GitHub from the node: rejected for now; the node has no credentials, and a file written by a GitHub-capable job keeps the tool offline and testable.

### Consequences

The step-down can remove a finished job's checkout 3 days (at worst 1 day) after its last ledger row while `/` is short; that job reclones to run again, and its evidence belongs on the PR or in the evidence store (`~/ci-fallback/evidence`, children kept 14 days). Unknown-owner dirs keep taking space until their owners act; the plan lists them. Rollback: `NODE_RETENTION_FLOOR_STEP_DAYS='[]'` disables the step-down, or reinstall 0.5.1.

### Verification

`tests/test_root_floor.py` (device accounting, Docker on and off `/`, the 3-day and 1-day steps with oldest-first order, running, unknown, reserved, off-`/` and PR-tied dirs, the open-PR file), `tests/test_shm_trees.py` (waiting jobs, the placeholder lane, the `.agent-job` creator rule). Live before and after numbers on frost-fang are in the same Learning of the agent memory vault.

## Pytest scratch volumes (2026-11-26, owner lira, review 2026-12-09)

### Context

On 2026-11-26 00:05 UTC the 5.9 GB LV `/ps` (frost-fang, `HEADLESS_PYTEST_SCRATCH_ROOT`, set on 2026-11-21 when the H1b guard moved pytest scratch off the rotational disk) was 100 % full and every CI fallback lane failed with `OSError [Errno 28]`, 370+ environmental errors blocking the merge gate of agent-skills PR 416. The pytest plugin (`headless_lane.pytest_adapter.scratch`) creates `run-<pid>-<random>` per session, removes it only on a clean exit (`retention=failed`, so a failed run keeps it on purpose) and never reaches its cleanup when the run is killed or hits `ENOSPC`. Nothing swept `/ps`: it is outside every root of the node's retention configuration. 51 `run-*` dirs held 2.3 GB of dead runs, three 11-21 agent-skills suite runs of 0.4-0.85 GB each; four xdist workers and per-test fixtures of 125 MB make one failing run take up to 0.9 GB, so six retained failures fill the volume and each further failure retains more (a feedback loop).

### Decision

`pytest_scratch_roots` names the volumes; `application/pytest_scratch.py` judges their direct children: `run-<pid>-<random>` with a dead pid goes after `pytest_scratch_dead_hours` (2 h) idle, and while the root holds more than `pytest_scratch_cap_gib` (4 GiB of 5.9) dead runs go oldest first after `pytest_scratch_cap_min_idle_minutes` (15). A live pid keeps its run; any other name has an unknown owner and is never a candidate. The shared gate still refuses paths a process holds, a container mounts, a running ledger job names, or that contain a socket. The 10-minute `shm-gc` guard judges the roots as well, so a full volume frees within a tick instead of waiting for the 6 h apply.

Since 0.24.1 the name decides before anything is read: on a volume of its own, a directory with another name, a link and a live run are listed without
their size, and the cap counts what the volume reports as used. On 2026-12-29 one unknown directory held a copied tool cache; every 10-minute run read all
of it, and under disk pressure a run took more than three minutes. Name only a volume of its own there, not a
bind mount: a bind mount reports the use of its whole backing filesystem, so the cap would always apply.

### Alternatives

- `HEADLESS_PYTEST_SCRATCH_RETENTION=never`: loses the evidence of failed runs and does not help a killed run.
- A cleanup trap in the gate: the killed and `ENOSPC` paths still leak; a sweeper covers every writer.
- A bigger LV: delays the same leak.
- `ci_scratch_roots` with its 14-day age: far longer than the volume's turnover and keyed by age, not pid.

### Consequences

A failed run's scratch is available for at most two hours: a dead run goes after two hours idle, and while the root holds more than the cap the oldest dead runs go after only 15 minutes idle, so do not rely on two hours during an incident; the junit and logs of the job are the durable evidence. A pid reused by a new process within the window keeps its run alive (conservative).

### Verification

`tests/test_pytest_scratch.py`: dead and recent runs, live pid, unknown names, the cap order, running ledger job, the full plan and the allowed-target check. On the node: `df /ps` before and after an apply, and no `ENOSPC` in new CI logs over the stated window.

## Self-contained tool venv (2026-11-30, owner lira, review 2026-12-14)

### Context

On 2026-11-30 08:36 UTC frost-fang `/ps` was again at 100 % of its blocks (5.9 GB) and of its inodes (393,216), and CI fallback runs failed with spurious errors. The 0.7.0 sweep of `/ps` was deployed and had worked until 2026-11-27 12:21 UTC. From the 18:18 UTC run on, every `node-retention-apply` and `node-retention-guard` run (6 h and 10 min timers) failed on import: `ModuleNotFoundError: No module named 'rich.console'`. The tool's `.venv` held symlinks into `~/.cache/uv/archive-v0/<hash>/`; that archive entry no longer existed (uv garbage-collects archive entries that no cache entry references, and several uv versions and lanes share the cache), so the venv was a set of dangling links. `uv run --project` did not repair it, because the dist-info metadata was still present. Three days of pytest runs then left 64 dead `run-*` directories on the volume, each up to 70,000 files.

### Decision

The deploy units set `UV_LINK_MODE=copy`, and the deploy procedure installs or rebuilds the venv with `UV_LINK_MODE=copy uv sync --frozen --reinstall`. The units check runtime imports before each run and fail explicitly if the environment is broken. The tool's runtime does not depend on a cache that other writers prune. The caller that created the symlinked environment is unknown: a historical gate fixture contains a symlink default, but is not evidence that the live installation used it. Version 0.7.1.

### Alternatives

- `uv sync` with the default link mode after each failure: repairs the symptom, and the next archive collection breaks it again.
- A dedicated `UV_CACHE_DIR` for the tool: isolates it but keeps a second cache to retain; a copy of about 40 MB is cheaper.
- A venv outside uv (system site packages): rejected; uv owns environments here.

### Consequences

The venv costs about 40 MB of real files and survives cache pruning. The existing `NodeRetentionStale` alert detects an old check timestamp; Prometheus recorded it firing during the incident, while notification delivery remains unverified. A missing series is not detected by that expression. `NodeRetentionMetricsMissing` checks the one currently verified retention host through the node-exporter discovery identity, and `NodeRetentionExpectedExporterMissing` distinguishes loss of that exporter. This is an explicit current-deployment selector, not a placement constraint or an inventory for future nodes: the retention deployment owner must update it when adding or moving a deployment and verify the discovered identity and alert tests. The pytest scratch policy does not count inodes, so inode exhaustion can precede the byte cap.

### Verification

`tests/test_deploy_units.py` checks the environment mode and preflight on both uv units; `tests/prometheus/node-retention-and-minecraft-alerts.test.yml` covers missing metrics, missing exporter, healthy target and stale timestamps. On the node: `.venv/bin/python -c "import rich.console, psutil"`, `systemctl --user start node-retention-guard.service` finishing with exit 0, `df /ps` and `df -i /ps` before and after the sweep, and a later guard run finishing green. Before and after numbers are in the agent memory vault under `Learnings/frost-fang/`.

## Tmpfs collection apart from the root hold (2026-12-01, owner lira, review 2026-12-15)

**Context.** On 2026-11-30 at 23:36 UTC the user guard and apply timers were stopped as a hold while root-disk
retention lacked a source-provenance gate. The guard was also the only driver of `shm-gc`, and the admission-time
sweep in the gate library had been removed the same evening, so nothing collected `/dev/shm/agent-jobs`. In 13 hours
tmpfs reached 8.86 GB while resident `Shmem` was 0.98 GB: about 7.9 GB of job trees sat in swap, `SwapFree` fell to
1-90 MB of 16 GiB and the gate refused every non-light job on its tmpfs budget (8452 + 1024 > 9216 MB) or its 32 MiB
hard swap floor. Memory PSI stayed at 0: the cost was refused admissions and a node one burst away from swap
exhaustion. The hold's concern was real for tmpfs too: the 24 h ceiling would have removed a finished lane's
checkout with uncommitted changes.

**Decision.**

1. Source custody under every tmpfs rule: before a tree becomes a candidate (rules 1-4, the cap included), the
   `SourceCustody` port reports Git work kept nowhere else. `GitCustody` walks the whole tree (dependency and build
   directories included, so a repository nested under an ignored directory is still found) and keeps it on unmerged or
   staged changes, a tracked file whose bytes differ from the indexed blob or that is missing without
   `skip-worktree`, an untracked file, any ref, stash or detached HEAD that reaches a commit no remote-tracking ref
   of a real server reaches (since 0.24.2, "Real Git servers"; including a submodule repository left under `modules`), an operation in progress (rebase or merge
   autostash), or a bare repository. A walk, read or git failure, an incomplete untracked listing, or hashing past the
   timeout is `SourceCustodyUnknownError`: the tree is kept and the reason reported. Without a wired adapter the
   planner's default answers unknown, so a composition that forgets it collects nothing. Apply checks custody again
   just before removal (`skipped-unpreserved-source`) and keeps a tree written during that check.
   The trees are untrusted and their repository configuration can name commands. `git status`, `git diff` and a
   racy-clean index comparison run `filter.<name>.clean` or `.process`, so no git command that converts work-tree
   content is used: git lists the index (`ls-files --stage`), the HEAD tree (`ls-tree`), untracked names
   (`ls-files --others`) and commits (`rev-list`), and the collector hashes the work-tree bytes itself (no-follow,
   non-blocking opens; an index path leaving the repository is unknown custody and a parent swapped for a link is a
   change). `assume-unchanged` is not trusted. Listing a split index refreshes its `sharedindex.*` mtime, so such a
   tree reads as written during the check and is kept. As further defence git runs with `core.fsmonitor`, hooks and
   every transport disabled (`GIT_ALLOW_PROTOCOL` empty), system and global configuration ignored and, on Linux, behind
   `setpriv --inh-caps=-all --ambient-caps=-all` (a missing `setpriv` is unknown custody). Reading the tree can refresh
   atimes under `relatime`; the planner re-reads the tree after the check, keeps it when it was written meanwhile, and
   records the observed newest read as the candidate's `activity_baseline_ts`, which apply compares instead of the idle
   window.
2. `node-retention-shm-gc@<user>.timer` (system units, 10 minutes after the previous run ends) runs `shm-gc` alone, from a built release
   environment (`~/node-retention-shm/.venv`), so a hold on root-disk retention no longer stops tmpfs collection.
   It runs as the user with `CAP_SYS_PTRACE` and `CAP_DAC_READ_SEARCH` only (ambient, bounded, `NoNewPrivileges`):
   since 0.8.0 the process scan fails closed when another user's `/proc/PID/{cwd,exe,fd,maps}` is unreadable, and
   tree measurement fails closed on container-owned directories. Removal still goes through the existing paths.

**Alternatives.** `git status` with filters switched off by configuration was rejected: driver names are chosen by the
repository, includes can add them, and every new git knob would need another override. Listing the repository's
configuration first and refusing repositories that define a driver has the same enumeration weakness. libgit2
(`pygit2`) runs no external driver, but it adds a C parser of untrusted data inside the process that holds the read
capabilities and does not expose the index flags. Restarting the guard would also run root `apply` under the open
provenance hold. Restoring the
gate's admission sweep would bring back an unmanifested `rm -rf`. Running `shm-gc` as root grants write power the
scan does not need. A user unit cannot hold capabilities.

**Consequences.** `shm-gc` also collects dead pytest runs on `pytest_scratch_roots` (named `run-<pid>-<random>`,
pid dead), which the root hold did not concern; they keep the 0.7.0 rules. The collector user is already
root-equivalent through the Docker socket, so the two read capabilities do not move the host's trust boundary, but
the release directory must stay writable only by that user. Content that a conversion would rewrite (autocrlf, LFS,
`ident`) reads as changed, so such a tree is kept. git runs without `CAP_DAC_READ_SEARCH`, so a work tree holding files the collector user cannot read has
unknown custody and is never collected even when its work is pushed: that is the fail-closed cost, not a leak. Trees
with unpushed work stay on tmpfs (resident or swapped out) until their owner pushes or removes them; they are listed in
the plan's skipped entries with the reason. Trees outside `/dev/shm/agent-jobs` remain outside this policy. Bytes not
in a Git work tree (an extracted archive edited in place) are not detected; that residual is accepted.

**Verification.** `tests/test_shm_custody.py` (custody under the idle rules, the 24 h ceiling and the cap; unknown
custody; the production wiring; real repositories: clean clone, untracked file, stash, local commit, deep nested
repository, no index write, broken repository, planted clean and process filters, index flags) and
`tests/test_deploy_units.py` (unit capabilities and command).
Live before and after numbers are in the agent memory vault.

## Source custody for CI job dirs (2026-12-01, owner lira, review 2026-12-15)

**Context.** On 2026-12-01 frost-fang `/` fell 2.5 to 5 GiB within about 3 hours of each CI burst and recovered only
through manual cleanup, while the user guard and apply timers stayed stopped (a hold set on 2026-11-30 because root
retention lacked a source-provenance gate) and `NODE_RETENTION_FLOOR_STEP_DAYS` on the node was `[]`. `~/ci-fallback`
held 28.5 GiB: `jra` 10.5 GiB and `decision-inbox` 8.4 GiB. `decision-inbox` was not in `ci_job_roots`, so the step-down
saw it as one directory whose newest write was always recent, and its roughly 71 checkouts of about 1.2 GiB were judged
by no rule. A manual prune of finished `jra` checkouts with clean Git custody freed 1.7 GiB; 5.3 GiB in 46 ledger-named
checkouts (`decision-inbox/r020`, `r021`, `rel-417dc61`) had no Git work tree and no lock file next to their
dependency directories, so nothing proved they could be rebuilt. The step-down of "Root floor on its own device" had no
custody check at all; only tmpfs trees did ("Tmpfs collection apart from the root hold").

**Decision.**

1. Job roots: the node lists `decision-inbox` in `NODE_RETENTION_CI_JOB_ROOTS` next to `ci-fallback` and `ci-fallback/jra`
   (the example environment shows it), so each checkout is a job dir judged by its own ledger rows. The root itself stays
   reserved and is never a candidate.
2. Custody gate on every `ci-job-ended` candidate, after the existing gate (protected globs, running jobs, open files,
   mounts, sockets, age and idle windows, open PRs):
   - `SourceCustody.unpreserved_work` (the 0.10.0 `GitCustody`) keeps the dir when any repository inside holds work kept
     nowhere else; an unobservable tree is unknown custody and is kept.
   - `TreeProvenanceProbe.inspect` (`WalkTreeProvenance`, read-only, no git, no link followed) reports whether the dir
     holds a Git work tree or bare repository, and whether it holds a dependency lock file (`package-lock.json`,
     `yarn.lock`, `pnpm-lock.yaml`, `uv.lock`, `poetry.lock`, `Cargo.lock`, `pubspec.lock`, `go.sum` and the other names
     in `LOCKFILES`), a lock file counts only as a non-empty regular file beside its manifest (`package.json`, `pyproject.toml`, `Cargo.toml`, `go.mod`, `pubspec.yaml` and the others in `MANIFESTS`), a `.git` only as a real directory or gitfile, and both are searched outside dependency, vendor and cache directories (`node_modules`, `.venv`, `site-packages`,
     `target`, `.gradle` and the others in `DEPENDENCY_DIRS`), because a lock file inside a dependency proves nothing
     about the job's own source. Unobservable means kept.
   - A dir with neither is not provably reproducible: it is never pruned, stays in the skipped set, and becomes an
     `OwnerNotice` (path, size, `who` of its newest ledger row, up to five job ids, reason) in the plan, in the manifest,
     in the `end` ledger row (`owner_notice_paths`, `owner_notice_bytes`) and in the gauges
     `node_retention_owner_notice_paths` and `node_retention_owner_notice_bytes`. A notice is a report to the owner, not a
     deletion proposal.
   - The planner re-reads the dir after the checks, keeps it when it was written meanwhile and records
     `activity_baseline_ts`, as for tmpfs trees. Apply repeats both checks just before removal
     (`skipped-unpreserved-source`, `skipped-unreproducible-source`).
   - A composition without a provenance adapter answers unknown and takes no dir.
3. Step days: the defaults stay `[3, 1]` and the node returns to them. Thresholds and owner: lira, review 2026-12-15;
   the 3-day step runs first, the 1-day step only for the shortfall the 3-day step cannot cover, oldest dir first, and
   only while `/` is under the 8 GiB floor. An empty list now shows in `floor_unmet_reason` ("the step-down is disabled")
   so a disabled policy cannot pass as a policy with nothing to take.
4. CI caches stay pruned by threshold without asking (standing rule); this change adds no cache rule.

**Enable steps (not executed by this change; the guard and apply hold stays until the owner lifts it).**

1. On the node, install the release into the deployed copy (`~/node-retention`), `uv sync --frozen`, and check
   `uv run node-retention --help` and `uv run python --version` (3.12 or newer).
2. Edit `~/.config/node-retention.env`: add the node's `decision-inbox` path to `NODE_RETENTION_CI_JOB_ROOTS` and set
   `NODE_RETENTION_FLOOR_STEP_DAYS='[3,1]'`; keep a copy of the old file.
3. Dry run: `uv run node-retention plan --json` under the admission ledger; confirm that every `ci-job-ended`
   candidate holds a repository or lock file, that `owner_notices` names the trees without custody (`r020`, `r021`,
   `rel-417dc61`, ...), that no candidate is tied to an open PR, and that no `ci-job-ended` candidate is a directory
   whose ledger rows are all nested below it (0.11.1 keeps those out and reports them).
4. The owner lifts the hold: `systemctl --user start node-retention-guard.timer node-retention-apply.timer` (the units
   exist; nothing in this change installs or enables them). The first `apply` writes its manifest before deleting.
5. Verify over 24 hours: root free stays at or above the floor after CI bursts, `node_retention_last_run_success` is 1,
   and `node_retention_owner_notice_paths` equals the number of trees reported to their owners.

**Rollback.** `systemctl --user stop node-retention-guard.timer node-retention-apply.timer` (back to the hold),
restore the saved environment file (`FLOOR_STEP_DAYS='[]'`, old roots) and reinstall 0.10.0. Removed checkouts are
re-cloned by the next job; their Git work was preserved or their lock file proved a rebuild.

**Alternatives.** Prune the trees without Git or lock files after the age gate: rejected, nothing proves them
reproducible and their owners may hold the only copy. Treat any lock file anywhere as proof: rejected, vendored lock
files inside dependencies would pass a tree that has no source of its own. Run `git status` in each checkout: rejected
for the reasons recorded under "Tmpfs collection apart from the root hold" (repository-chosen filters). Raise the floor
or the step days: rejected, it hides the unowned trees. A separate owner-notice ledger event per run: rejected, the
6-hour apply timer and the 10-minute guard would repeat the same rows; the manifest, the `end` row fields and the
gauges carry the state once per run.

**Consequences.** The 5.3 GiB without custody stays on `/` until its owners push, add a lock file or remove it, and the
notice names them. The walk reads every checkout it considers (dependency directories are pruned from the lock search,
but `GitCustody` still walks them), so a plan under the floor takes longer on a loaded disk; candidates are checked only
after the cheaper gates and the step stops at the shortfall. Embedders that build `Ports` themselves must wire
`provenance`, as they had to wire `custody` for tmpfs in 0.10.0.

Accepted residual: the proof is per directory, not per byte. A job dir that holds a clean repository or a lock-paired
project is reproducible as a whole; sibling output or Git-ignored files next to it are not examined, and an unborn
repository passes custody. The notice list and the 3 and 1 day idle gates bound the exposure, and a stricter rule
(every top-level entry inside a verified work tree) is a follow-up. The notice gauges report the dirs seen by the last
step-down, which looks only at ledger-ended dirs it reaches before the shortfall is covered and only while `/` is under
the floor; a failed run publishes no notice gauges. Apply hashes each candidate again right after the plan did, and
re-reads the job ledger after the checks (a job that started on the path meanwhile keeps it).

**Amendment 0.11.1 (2026-12-01): custody per checkout.** The independent review of 0.11.0 found that with
`decision-inbox` missing from `ci_job_roots` the inbox was one child, and one checkout holding a lock file made the whole
inbox reproducible while checkouts without custody (the `r020`/`r021` class) were never examined. Decision, superseding
the "follow-up" above for grouping dirs: (a) a child whose ledger rows all name a path two or more levels below it is a
grouping dir; it is never a candidate and becomes an owner notice telling the owner to list it in `ci_job_roots`;
(b) when a tree's own top level holds no repository or lock-paired manifest and custody exists only below it, every
non-dependency top-level directory must bear custody on its own (`TreeProvenance.unproven_entries`), at plan and again at
apply. Unknown stays kept. Alternatives: reserve `decision-inbox` in code, as `jra` is (rejected: covers one name, not
the class); require custody for every top-level entry of every job dir (rejected: build output beside a locked project
is normal, so ordinary checkouts would never be pruned). Residual: a job whose only ledger paths are deep below its dir
(`job/a/b`) is kept and reported until its root is configured; that is the fail-closed price. Verification: the
`grouping dirs` tests in `tests/test_ci_job_custody.py` (one custody-bearing checkout beside none, missing root config,
rows below the dir, an active job, a row naming the dir, apply re-check, and the real walk on a container).

**Amendment 0.11.2 (2026-12-01): one recursive custody rule.** Review 3 of 0.11.1 showed that rule (b) checked only the
direct sub-dirs of a container, with the old "custody anywhere below" test on each, so a nested container
(`inbox/batch/{r019 locked, r020 output only}`, a row naming `inbox/batch`), a stray lock pair at the inbox top beside an
output-only `r020` that a row names, and a loose `r020.tgz` beside a locked checkout each left the inbox a candidate
with no notice; the real fallback root holds loose `.tgz`, `.apk` and `.log` files beside checkout dirs. Decision,
superseding rule (b): a dir is a candidate only when every entry beneath it is covered, judged by one recursive rule.
A directory whose own top holds a Git work tree or bare repository is covered whole (`SourceCustody` checks the work
tree). A directory whose own top holds a lock pair is covered whole, except a path a ledger row names below it: loose
files never confer custody to a sibling dir that the ledger names as a job checkout, so that path is judged on its own by
the same rule. Any other directory is a container, covered only when each entry is; loose files, links and dependency
dirs at a container top are unproven, which keeps every ancestor of them and reports the paths to the owner. Empty
dirs hold nothing; chains of containers deeper than 64 levels are unknown and kept. The step-down records the ledger
paths on the candidate, and apply re-judges with them. Alternatives: count only loose files at the candidate's own top
(rejected: another special case, still blind one level down); treat every ledger path as a boundary, also below a Git
work tree (rejected: rows commonly name a sub-dir of a checkout, and Git custody already covers the work tree);
require custody for every entry even inside a locked project (rejected: a project's own build output and logs sit
beside its lock file, so ordinary checkouts would never be pruned). Residual: a lock-file project without Git whose
ledger rows name a sub-dir without a lock file of its own is kept and reported; that is the fail-closed price.
Verification: the `one recursive rule` tests in `tests/test_ci_job_custody.py` (the three review-3 shapes through the
real walk and the planner, a fully covered control that stays a candidate, depth, ledger boundaries below a lock file
and not below Git, links and dependency dirs at a container top, the depth bound, and apply re-judging with the planned
boundaries), plus the 0.11.1 grouping tests unchanged.

**Amendment 0.11.3 (2026-12-01): an allow-list, no custody inferred upward.** Review 4 of 0.11.2 showed that a stray
lock pair at the inbox top still covered an output-only sibling `r020` unless a ledger row named that exact existing
dir: a row naming a vanished sub-dir of `r020` (the shape the 0.11.2 alternatives call common), a row naming a file
inside it, a row naming `R020`, or no row at all each left the inbox a candidate with no notice, and a 0.11.2 test
asserted the vanished-path case. Three rounds (0.11.1 grouping, 0.11.2 recursion with ledger anchors) each inferred a
parent's custody from what lies below it, and each left a sibling that the inference missed. Decision, superseding
amendments 0.11.1 (b) and 0.11.2: the step-down takes only allow-listed dirs. A dir is a candidate when (1) a ledger
row names it exactly, after normalization, case-sensitive; (2) it exists, is a real directory, and resolves to the same
path below the configured root (no link on the way); (3) it is not a configured root, a reserved path or a kept name;
(4) it holds custody of its own: a Git work tree or bare repository at that path, or a lock file beside its manifest at
that path's top; and (5) no ledger-named path below it fails (1)-(4). Of nested candidates the outermost is taken.
Everything else in the child dir of the root is never a candidate: when the child itself is not taken, it is kept and
reported to its owner in one notice that lists each named path that failed and why. `SourceCustody` still keeps Git
work kept nowhere else, unobservable custody still keeps the dir without a notice, and apply re-checks the
candidate's own custody. Alternatives: treat a lock dir with any ledger path below it as a container (review 4 option
1, rejected: still infers custody from content, so the next unnamed sibling shape reopens it); resolve anchors to their
deepest existing prefix and judge every sub-dir of a lock dir with an anchor below it (option 2, rejected: two more
special cases on the same inference). Consequences: a job whose rows name only a sub-dir of its checkout (`job/client`)
is pruned only when that sub-dir holds its own custody, and the checkout dir is otherwise kept and reported; a dir
copied into the root that no row names is never pruned by this rule. Residual: a named dir with its own lock pair
still covers unnamed content inside it (its own build output, or anything copied into it), and a Git work tree covers
ignored content (`git_custody.py`). Verification: the `allow-list` tests in `tests/test_ci_job_custody.py` (review-4 Q1
to Q4 and the named-inbox variant, review-3 P2 to P4, review-2 P1 and rows only below the checkouts, an active job,
nested named dirs, a link and a configured root, and apply re-checking own custody) and the walker tests on real
directories (custody only at the path itself). The 0.11.2 test that encoded the gap (a missing path is no boundary) is
deleted with the recursive walker.

**Amendment 0.11.4 (2026-12-01): the job ledger row schema is checked.** Review 5 of 0.11.3 found that a row that parses
as JSON but has a wrong-typed field was skipped by every reader (`JobDirHistory`, `running_job_paths`, `job_lanes`
test `isinstance(id, str)`), so a live job whose start row carried an integer `id` held nothing, and plan and apply
deleted its dir (probe R16b). Decision: the adapter that reads the ledger validates each row against a typed schema
(`domain/ledger_rows.py`, pydantic, strict, extra fields allowed) and fails closed with `LedgerRowInvalidError`, a
subclass of `LedgerUnreadableError`, naming the line and the field but not the value. The plan stops; apply re-reads
the ledger for every entry, so a bad row appended after the plan fails each entry before removal and the run is
reported as failed. Alternatives: skip bad rows with a warning (rejected: that is the bug); validate inside each reader
(rejected: three readers, one more is easy to miss); reject rows without `pid` or with a relative `where` (rejected:
the node's ledger holds such rows today, a missing `pid` already counts as running, and a relative `where` is an agent's
label, not a path). Residual: a live job that names its dir only through a relative label protects nothing, as before
(review 5, R16c). Verification: `tests/test_ledger_schema.py` (integer `id` on a live job, each wrong-typed field
including the value never appearing in the message, a missing `pid` that still protects, free-form fields, mixed
rows with and without the age tolerance, a complete final row without newline, and R16b through the planner and the
applier).

**Amendment 0.17.0 (2026-12-23): proof for old malformed rows, PRs by repository, the image answer as a metric.**

1. *Old malformed rows (issue 169).* The tolerance skipped every malformed row older than 48 h. A job may run for longer,
   so skipping its `start` row removed the only protection of its directory. An old row is now skipped only with a proof
   that it hides no job: the row itself is an `end` or `refused` row, or a later valid `end` or `refused` row names its id.
   A line that is not JSON may hold several torn rows, and each needs its own proof (since 0.17.1 they are counted by `{`,
   because a row can be torn before its `ts`). Without proof the read fails closed as for a recent row. Recovery: append an `end` row with the id of the malformed row once the job is known to have ended;
   for a row whose id is lost, move the line to a side file after checking the node's processes. Replayed on the build
   node's ledger (70,600 lines) the rule skips the same three rows as before, all torn `end` rows. Alternatives: a longer
   tolerance (moves the limit, keeps the bug); treating the row's path as running for ever (a torn row may have no path).
2. *PRs by repository (issue 142).* A PR number protected directories of every repository. The feed's detail file now lists
   the repositories it covers (see [open_prs_feed_adr.md](open_prs_feed_adr.md)), and a reference is matched exactly when
   its repository is known: the ledger row's new optional `repo` field (`owner/name`), `owner/name#12` in the text, or a
   name whose part before the number is exactly a covered repository (`<repo>-pr12-<sha>`). Anything else, a repository
   the feed does not cover, rows that disagree, or a missing, stale or malformed detail file falls back to the number
   alone, the keeping side. Since 0.17.1 this also holds when the directory name matches a covered repository. Free text
   in front of a number is not read as a repository, because a wrong guess would release a directory whose PR is open. Gate runners get the benefit by writing `repo` in their start rows.
3. *Image answer (issue 123).* `guard` publishes the `verify-images` result as `node_retention_protected_images_ok` (0 on
   a violation or a failed lookup) every 10 minutes. The maintenance stack's `image-retention.sh` reads it before it
   releases or prunes images and stops when the value is not 1, the gauge is missing or the check is older than an hour.
   A node without the file has no node-retention and no protected images, so the job runs there as before. Alternatives:
   running the tool inside the maintenance container (it needs Python and the node's private settings there); a second
   copy of the protected list in the stack (two lists drift). Rollout order: node-retention 0.17.0 first, then the
   `disk-cleanup` service; the other way round the job refuses to prune until the gauge appears.

Verification: `tests/test_ledger_schema.py` (planner and applier with an old malformed start row, each torn shape),
`tests/test_root_floor.py` (one number in two repositories, unknown prefixes, disagreeing rows, a degraded detail file),
`tests/test_protected_images.py` (the gauge) and the repository's `tests/test_image_retention_script.py` (the gate).

**Verification.** `tests/test_ci_job_custody.py` (decision-inbox as a job root, trees without custody reported once and
never candidates, unpreserved or unknown custody kept, no adapter takes nothing, write during the check, apply
re-checks, notices in the manifest, ledger row and metrics, the empty step list, the 3 and 1 day defaults, and
`WalkTreeProvenance` on real directories) and `tests/test_root_floor.py` (the step-down itself). Live before and after
numbers: a plan run on frost-fang under the admission ledger, recorded in the agent memory vault.

## Guard and apply as system units (2026-12-02, 0.12.0, owner lira, review 2026-12-16)

**Context.** On 2026-12-02 frost-fang `/` was 97 % full (2.4 GB free, under the 4 GB critical alert) and a CI run was
refused by the gate with a root-free-space host guard error. The user guard and apply timers had been stopped since
2026-11-30 (a hold, see "Source custody for CI job dirs"), and they could not have enforced the floor anyway: since 0.8.0
the process scan fails closed for a user without `CAP_SYS_PTRACE` and `CAP_DAC_READ_SEARCH`
(`IncompleteProcessScanError` on `/proc/1/cwd`, reproduced with `systemd-run --uid=atelo` without capabilities), and a
user unit cannot be granted capabilities. Only `shm-gc@` had been moved to a system unit. The same plan and apply
through a transient system unit with those two capabilities freed 5.4 GiB (root free 4.0 to 7.2 GiB) in one run, with
the manifest written first.

**Decision.** `node-retention-guard@<user>` and `node-retention-apply@<user>` are system unit templates with the same
shape as `shm-gc@` (User=%i, the two ambient capabilities, bounding set, `NoNewPrivileges`, `Nice=10`, idle I/O class,
built release venv, import preflight). The timers keep their intervals (guard 10 minutes after the previous run ends,
apply every 6 hours). The user units are removed from `deploy/`; `tests/test_deploy_units.py` asserts the capabilities,
the venv entry point, the preflight and that no user unit remains.

**Alternatives.** Run the user units under `sudo`: rejected, full root for a collector. Relax the fail-closed scan for
unreadable `/proc` entries: rejected, an unobserved process may hold a job dir open. Keep the user timers and rely on
`shm-gc@` plus manual cleanup: rejected, it left the root floor unenforced for two days.

**Enable steps.** `sudo install -m 644 ~<user>/node-retention/deploy/node-retention-{guard,apply}@.{service,timer} /etc/systemd/system/`,
`sudo systemctl daemon-reload`, `sudo systemctl disable --now` the old user timers
(`systemctl --user`), then `sudo systemctl enable --now node-retention-guard@<user>.timer node-retention-apply@<user>.timer`.
**Rollback.** Disable the two system timers and `systemctl --user enable --now` the saved user units (held state).

**Verification.** `tests/test_deploy_units.py`; on the node the guard run exits 0, `node_retention_last_run_success`
is 1 and `node_retention_root_free_bytes` stays at or above the floor over 24 hours of CI bursts.

## Stray tmpfs entries (0.13.0)

Context: the tmpfs rules judged only the job trees. Entries that jobs wrote directly under `/dev/shm` were never
collected and stayed in RAM and swap for days.

Decision: `shm-gc` judges directories directly under `/dev/shm` that belong wholly to the service user: removed after
48 h without a read or write (longer than the `relatime` update interval), behind the same open-file, container-mount, socket, running-job and Git custody gates as the job trees.
Job trees, lane temp roots, semaphores, other rules' roots, symlinks, plain files (possibly the only copy of an archive) and trees holding other users' files
are excluded. An empty `NODE_RETENTION_SHM_STRAY_ROOT` disables the rule.

Alternatives: asking every job to clean up (already the rule, and the leftovers are what remains of it); a size cap
only (leaves small leftovers forever). Consequence: a directory used as storage under `/dev/shm` disappears after two days.
Verification: `tools/node-retention/tests/test_guard_backoff_and_strays.py`.

## Idle time ignores the collector's own reads (0.14.0)

Context: on a build worker a timer run of `shm-gc` reported 0 candidates and 78 skipped while about 40 tmpfs trees had
seen no write for more than 48 h, held no open file, cwd or mount, and named no running job; a manual cleanup then
returned about 1.9 GB of swap. The skipped trees read as "used N h ago". Reproduced on the node: a tree whose every
timestamp was 72 h old read as 0.0 h idle right after one `GitCustody.unpreserved_work` call. The check hashed each
tracked file with a plain `open`, and git itself read `.git/{config,HEAD,index,refs,objects}` and every `.gitignore`;
on a `relatime` mount each first read refreshes the atime, and `TreeStats.newest_ts` counts file atimes. The section
"Tmpfs collection apart from the root hold" had handled this within one run (`activity_baseline_ts`), but not across
runs: whenever a run judged a tree without removing it (a dry run or `plan`, a tree kept by custody, an interrupted
apply), the next runs saw a fresh read and kept it for another full 24 h or 48 h window, and the check then repeated.

Decision: the collector's reads do not move the idle clock. (1) Custody hashing opens with `O_NOATIME`, like
`read_record` already did; for another user's file the kernel refuses it (EPERM, the collector holds no `CAP_FOWNER`)
and the file is opened plainly; any other error stays an error and the custody is unknown. (2) `LocalFileSystem.stats`
counts Git metadata (files below a `.git` directory, the `.git` file of a linked worktree or submodule, `.gitignore`,
`.gitattributes`, `.gitmodules`) by mtime only,
because git reads it on every command and offers no way to read without updating atimes. (3) Each run prints its skip
reasons grouped by rule with a count and an example path (the ten largest groups, then an "N more groups" line), so
the journal shows why entries were kept. The new output is a backward-compatible addition, so the release is 0.14.0.

Alternatives: restoring atimes with `utime` after the check (needs ownership too, changes ctime, and would erase a
genuine read made during the check); persisting a per-tree record of the atime the collector caused (state that can go
stale and that hides a genuine read within the `relatime` interval); judging idle by mtime only (drops the read signal
that protects a tree used read-only, such as a venv); granting `CAP_FOWNER` (write power over every file's metadata).

Consequences: every keep rule is unchanged (open file or cwd, container mount, socket, running job of the ledger, a
write anywhere or a read of a work-tree file, Git custody). A read-only git command run by a job (`git log`) no longer
counts as a use on its own; a job still running is protected by the process scan and the ledger. Residual: tracked
files that belong to another user (written by a root container) are still opened plainly. Under `relatime` a plain
read refreshes an atime only when it is older than the mtime or older than 24 h, so the rules with short idle windows
(dead pid 1 h, finished lane 120 min, the cap) are unaffected: the first check refreshes the atime and the next ones
within 24 h do not. The 24 h ceiling (rule 2) is affected: its gate opens exactly when the atime turns 24 h old, the
custody check then reads the foreign-owned file and refreshes it, and the tree is kept for another 24 h, repeatedly.
Such a job tree is therefore collected only by the shorter rules or the cap, never by the ceiling alone; it shows in
the grouped skip reasons as "used N h ago, gate 24 h". Stray trees are not affected because the stray rule only takes
trees owned throughout by the collector user.

Verification: `tools/node-retention/tests/test_self_read_idle.py` (O_NOATIME and the EPERM-only fallback; Git metadata, including the `.git` file of a linked worktree and a submodule,
by mtime only; a real custody check leaves the idle clock where it was on a filesystem that records reads; a tree
judged by one run is still a candidate on the next; and with the real filesystem and custody adapters an idle tree
stays kept for a live process, a container mount, a recent write or work-tree read, a running job's ledger row and
unpushed work). On the node: the grouped skip reasons of the timer runs no longer list idle trees as "used 0.0 h ago".

## Container mount scan races (0.14.1, wording and hardening 0.14.2)

Context: the mount scan ran `docker ps -aq` and then one `docker inspect` over every id. On a build worker where short
job containers start and stop all the time, a container removed between the two calls made the daemon answer
`error: no such object: <id>` and the whole inspect exit 1, although it still printed the other containers' mounts.
The scan raised, the apply entry failed and the guard unit failed on consecutive runs; nothing was deleted, but nothing
was collected either.

Decision: a removed container mounts nothing, so that one answer is tolerated, and nothing else. When `docker inspect`
exits non-zero and every stderr line is "no such object/container" for an id the scan asked about (current and older
CLI wordings), those ids are dropped and the remaining ids are inspected again on their own; the output of the failed
call is not used. The scan then lists containers again and inspects any id it has not seen, until a listing brings
nothing new, so a container created during the scan is read too. The inspect runs with `--type container`, so an id
can never resolve to an image, network or volume. `MountScanError` is raised, and the run fails closed as before, for:
an inspect that exits non-zero with any other stderr line, with empty stderr, or naming an id the scan did not ask
about; a listing (`docker ps -aq`) that exits non-zero; a listing or inspect that times out or cannot be started; and
a listing that still brings new ids after 5 rounds. (In 0.14.1 a failing or timed-out listing still raised the raw
`CalledProcessError` or `TimeoutExpired`; it failed closed, but not with this type. 0.14.2 wraps it.)

Alternatives: ignoring the exit status and using whatever stdout printed (a daemon error would read as "no mounts",
which would make mounted paths deletable); inspecting one container per call (one process per container on every run,
and the same error handling is still needed); `docker events` to follow changes (a long-lived subscription for a
10-minute timer).

Consequences: the guard and apply runs no longer fail because a job container finished during the scan. A container
removed during the scan is not protected, which is correct because its mounts no longer exist. Verification:
`tools/node-retention/tests/test_docker_mount_scan.py` (removal before the inspect in three CLI wordings, removal
between retries, creation during the scan, another daemon error, a mixed error, an unknown id, an inspect exit with
empty stderr, a listing that never settles, an inspect timeout, a listing that exits non-zero, times out or cannot be
started, and `--type container` on every inspect); on the node, the guard unit result after the deploy. Known gap,
unchanged: the mount snapshot is taken before removal, so a container created between the scan and the removal is not
seen. The running-job ledger check and the open-file scan run before the mount scan, so they protect at their own
point in time and do not close that window; the race is unchanged by 0.14.1 and 0.14.2.

## Process scan races (0.14.3)

Context: the process scan reads `/proc/<pid>/{cwd,exe,fd,maps}` for every pid. For a pid with no cwd or exe link (a
kernel thread or a zombie) it recorded `(state, start time)` from `/proc/<pid>/stat` as the identity and failed the run
with `IncompleteProcessScanError: process identity changed during scan` when the second read differed. A kernel worker
is a live task whose scheduler state moves between idle, running and uninterruptible from one read to the next, so on a
busy build worker about a third of the tmpfs collections and some guard runs failed on kernel worker pids (low pids and
dynamically created `kworker` pids alike). A zombie reaped during the scan failed too ("cannot verify process state"),
and a task in the middle of exiting (links already gone, not yet a zombie) failed with "process reference vanished".
Nothing was deleted, but nothing was collected either, and tmpfs pressure stayed up.

Decision: the identity of a process is its start time (clock ticks since boot), which only pid reuse changes. The
scheduler state is not identity, and neither is the command name: a kernel worker's name carries the workqueue it is
serving (`kworker/1:1H-kblockd`), so it changes for the same task. Each pid is read in one pass that records the start
time first and checks it again whenever a reference is missing and at the end:

- the stat file answering ENOENT or ESRCH means the process exited: what the pass saw is kept (a dead process's paths
  can only protect more) and the scan moves on;
- a different start time means the pid was reused: the pass is discarded and the pid is read again from the start, so
  the new process is read rather than assumed gone;
- a missing link on a live task that is neither a kernel thread nor a zombie (an exit in progress) is read again too;
- after 3 passes on one pid that never settle, the scan raises `IncompleteProcessScanError` and fails closed as before.

Permission errors and an unreadable or malformed stat file still fail closed at once; they are not races.
`ProcProcesses` moved to its own module, `adapters/proc_processes.py`.

Alternatives: retry the whole run (the guard unit would still report failure, and a busy node may never produce a
stable full pass); drop the identity check (a reused pid would mix two processes' references and could hide the new
one's); compare the command name as well (rejected for the kernel worker renaming above); retry without a bound
(a pid that keeps changing would stall the timer).

Consequences: tmpfs collection and the guard no longer fail on ordinary kernel thread activity and process exits. The
scan still observes each process at a point in time, and an unreadable `/proc` still fails closed. Verification:
`tools/node-retention/tests/test_proc_process_scan.py` (a kernel thread changing state during one pass, an exit during
the scan, a pid gone before it is read, a zombie reaped during the scan, an exit in progress settling on the second
pass, pid reuse reading the new process and dropping the old one's paths, a pid that never settles failing closed after
the bound, a live user task without links failing closed, stat parsing including a non-ASCII command name); on the
node, the shm-gc and guard unit results after the deploy.

## Zombie thread-group leaders (0.14.4, thread retry bound and known limits 0.14.5)

Context: when a process's main thread calls `pthread_exit` while other threads keep running, the leader's
`/proc/<pid>/stat` reads `Z`. Its cwd and exe links are gone, its `fd` directory lists nothing and its `maps` is empty,
because the leader released its own file table, filesystem context and address space; the threads still hold theirs.
The scan accepted such a leader as a linkless zombie and returned no paths for the whole process, so a tree held open
only by a surviving thread looked unused and could be removed while in use. This predates the 0.14.3 change; the 0.14.3
review found it.

Decision: when a pid's last read in a pass shows a zombie (not a kernel thread), the scan lists `/proc/<pid>/task` and
reads every thread's cwd, exe, descriptors and mappings with the same rules as a process: a thread that is gone or a
zombie holds nothing, and a live thread whose references cannot be read is unsettled. An unreadable `task` directory
fails closed at once. The check uses the last read, so a leader that exits while its own references are being read
still has its threads read. A whole zombie process (every task `Z`) holds nothing, as before.

Since 0.14.5 each thread has its own retry bound (3 reads, like a pid): a thread caught between running and gone, which
a busy thread pool produces all the time, is read again on its own instead of restarting the whole pid, so thread churn
in one process cannot use up the pid's bound. A thread still unsettled after its bound fails the scan closed, naming the
thread (`/proc/<pid>/task/<tid>`).

Alternatives: read `/proc/<pid>/task/*` for every process (it would also cover the limitation below, but the process
scan runs again before every single stale-file removal, and on a build worker with thousands of threads that multiplies
its cost); treat a zombie leader as unknown and fail closed (correct but would fail every run while such a process
exists, which some runtimes do on purpose); one bound for the pid and its threads together (0.14.4: thread churn in a
large pool could fail the scan with nothing wrong).

Known limitation: for a process whose leader is alive, only the leader's view is read. A thread that called
`unshare(CLONE_FILES)` or `unshare(CLONE_FS)`, or was created by `clone` without `CLONE_FILES` or `CLONE_FS`, can hold a
descriptor or a working directory that the leader's `fd` and `cwd` do not show. Ordinary thread libraries (pthreads,
language runtimes) share both, so this needs a process that unshares on purpose; the running-job ledger check and the
idle-time rule (a tree written or read recently is kept) still apply to such a tree, and `inspect-handles` (lsof) is
available to check one by hand. A zombie leader's threads are read one by
one, so the limitation does not apply there.

Consequences: a process whose leader exited keeps its trees protected through its threads. Verification:
`tools/node-retention/tests/test_proc_process_scan.py`: a zombie leader with a live thread holding a path, a leader that
exits during its own read, a whole zombie process, an unreadable `task` directory, a live thread whose references cannot
be read (fails closed naming the thread), a thread caught exiting and read again without rereading the process, a thread
that exits during the read, and a real-kernel test (Linux) where a probe's main thread calls `pthread_exit` while a second
thread holds a file open in a scratch tree: the zombie leader's threads must report the file, and the whole-process
scan must either report the tree in use (with the unit's capabilities or as root) or fail closed (unprivileged: the
zombie leader's own `fd` directory is unreadable), never report it unused.

On-node probe, 2026-12-08, build worker, the same probe scanned with `systemd-run` under the unit's own security
settings (`User=` the unit user, `AmbientCapabilities=` and `CapabilityBoundingSet=CAP_SYS_PTRACE CAP_DAC_READ_SEARCH`,
`NoNewPrivileges=yes`), the 0.14.3 code taken from its release tag:

```text
probe: leader Z, tasks Z S
leader fd entries visible with the unit's capabilities: 0
live thread fd entries pointing into the tree: 1
0.14.3 (tag source) (no thread read): tree in use = False
0.14.4 (deployed) (reads threads): tree in use = True
```

## Trees that change while they are read (0.14.5)

Context: the tree walk lists a directory and then stats each entry. A job that renames or removes a temporary file
between the two (for example a peak-memory sampler rewriting its `.cpeak.n` file) made the stat answer ENOENT. The walk
raised `IncompleteTreeError`, planning aborted, `shm-gc` failed, and the guard unit failed with it although the root
filesystem was above its floor: six times on one build worker between 2026-12-04 and 2026-12-08, across versions. No
tree was deleted, but no tmpfs was collected on those runs either.

Decision: a vanished entry is evidence that something is working in the tree, not an unknown. Below the tree's root, an
entry that answers ENOENT to its stat, or a subdirectory that answers ENOENT when it is listed, raises
`TreeChangedError` (a subclass of `IncompleteTreeError`), and the tree is recorded as "changed while it was read, in
use" and kept for the run. Every other error (EACCES, EIO, the tree's root itself missing) still leaves the tree
unknown: it is recorded as "unreadable while judged, kept" and also kept. In both cases only that tree is affected: the
tmpfs job trees, strays, pytest scratch runs and every path judged by the planner's gate go on with the other
candidates, so one tree cannot fail `shm-gc` or the guard. At apply time a tree that changes during the removal checks
is skipped as used (`skipped_recent`), not failed; a removal that fails for any other reason after it was planned is
still a failed entry and fails the run, because an action that was decided did not happen.

Alternatives: retry the walk (a busy job keeps changing its tree, and a retry only moves the race); ignore the vanished
entry and finish the walk (the newest timestamps could then come from older files and make an active tree look idle);
keep failing the run (the previous behaviour: correct but it stopped all collection whenever any job was busy).

Consequences: a busy job keeps its tree, as it should, and the rest of tmpfs is collected on the same run. An
unreadable tree no longer stops the run; it is visible in the skip list instead of as a failed unit. Verification:
`tools/node-retention/tests/test_tree_changes_while_read.py`: an entry removed between listing and stat and a
subdirectory removed before it is listed raise `TreeChangedError` on the real filesystem, a missing root stays an
unknown, a changed or unreadable job tree is kept while another is collected, a tree that changes during the removal
checks is skipped without failing, and the guard succeeds above the floor with one changing tree.

## Guard back-off (0.13.0)

Context: with the root floor violated and nothing to free on that filesystem, the 10-minute guard repeated a full
plan, including Docker's disk usage report, with no possible effect.

Decision: after such a successful run the guard waits 6 h or until free space drops another 512 MiB, and never waits
below 2 GiB free. The scheduled `apply` is
unchanged, and the free-space metric and its alert still publish every 10 minutes. Alternative: lowering the floor,
which would silence the alert that reports the real condition. Verification: the same test file.

## Build output in non-git job dirs (0.15.0, 2026-12-08, review 2026-12-22)

Context: CI job trees unpacked without `.git` are kept whole by the custody rules, so their Flutter build output
(`build`, `.dart_tool`) accumulated for more than a week and the root filesystem fell under its floor while the guard
planned nothing.

Decision: a `build-output` rule, active by default, below the CI job roots and non-kept scratch roots. A candidate is a
directory holding `pubspec.yaml` and `pubspec.lock` with no `.git` at it, above it up to the root, or inside its output.
Nothing in the project may have been written for 48 h or read for the idle window, and at least 32 MiB must be
removable. A running ledger job, a mount point, an open file, or a process or container mount at the project or one of
its folders below the root keeps it. Only `build` and `.dart_tool` content goes; `build/app/outputs` (APK, AAB, R8
mapping, in any module) and any `*.apk`, `*.aab`, `*.apk.idsig`, `*.ipa`, `*.symbols`, `mapping.txt` or
obfuscation map JSON stay. Folder times are restored after each removal so the other age rules are not reset, and a job
dir the floor step-down takes whole (existing rule) replaces the build-output entries inside it. A folder that cannot
be listed is reported and passed over. A bare Git repository in the output keeps the project, and protected paths inside
it stay. The ledger and activity checks repeat after the apply-time scans. The manifest lists every removal and kept artifact before
anything is deleted, `plan` and the journal show the same list, and `apply` repeats the checks, removes only the listed
paths and verifies the kept artifacts afterwards. The rule runs on every `apply`, above or below the floor, because the
output is rebuildable and idle; it does not need pressure to justify it.

Alternatives: removing the whole job dir (rejected: sources there have no custody); only under the floor (rejected:
the floor was already violated when this was found, and idle output has no value); also `node_modules`, `.venv` and
`target` (not taken: some are deployed runtimes used in place; add a kind when evidence shows it accumulating); `git
clean` or `flutter clean` (the trees have no Git, and `flutter clean` deletes the artifacts and needs the SDK).

Consequences: a later build in such a tree starts cold. A project written by nothing but still wanted for its web
output loses it after 48 h; release web bundles belong in an artifact store. `NODE_RETENTION_BUILD_OUTPUT_ENABLED=false`
turns the rule off. Verification: `tools/node-retention/tests/test_build_outputs.py`; on the node, `plan` and the
apply manifest after deployment.

## Framing retention writes (0.15.1, 2026-12-20)

Context: Retention and JRA publish to the same local append-only ledger. A previous partial append could join the next
retention event into one malformed line. Recent corrupt rows block guarded cleanup because they may carry evidence of an
active job. The reader accepts empty framing lines and keeps physical line numbers when diagnosing corrupt records.

Decision: Emit the leading newline, the unchanged JSON object and the trailing newline with one write on a local
`O_APPEND` descriptor. Preserve the existing record schema and configured ledger. An unsuccessful or partial write
raises a typed error and the next writer supplies its own boundary. Keep the original fragment so the retention reader
continues applying its existing malformed-row policy. No second repair write races with another writer.

Alternatives: The existing JRA CLI validates admission events and bounds their payload. Retention's `io-light` start
describes a cleanup run without claiming a JRA admission envelope. Its tree GC note can carry multiple removal
diagnostics. Reusing the admission command would require a new compatible observer interface or lose evidence. Use the
same framing protocol through the standard native file API until there is a compatible publisher interface. Inspecting
the tail before appending races with another writer. A lock or replacing the file disturbs independent writers.

Consequences: Framing adds blank lines. Retention's reader already skips them, but older JRA readers take fixed physical
tails of 12,000 lines for live jobs, 400 for free-core estimation and 4,000 for reports. Those readers can lose recent
records sooner even when the JSON still parses. The compatible JRA reader uses logical records and fails closed when
its bounded scan cannot establish the window. This change preserves retention's manifest, event data and read policy.

Rollout: Deploy the JRA reader with logical windows and fail-closed admission first. Before enabling framed writes,
verify it on isolated legacy, framed and mixed ledgers, including recovery from extra blank lines and admission
refusal when the bounded scan is insufficient. Roll out the compatible writer release to both Retention installations
(the apply/guard runtime and the dedicated tmpfs collector) and verify each unit and its ledger events independently.
Full protection requires every remaining writer of the shared ledger to use the new framing. If either writer needs
a rollback, keep the compatible JRA reader installed. Earlier framed rows remain readable only with the correct
logical horizon, even after a writer rolls back.

Verification: `tools/node-retention/tests/test_ledger_schema.py` covers a torn legacy/JRA row before a retention
append, a short retention append before a framed successor, physical line diagnostics and failed writes.

## Regenerable subtrees and finished-lane directories (0.16.0, 2026-12-22)

Context: on a CI build node swap sat at 15.7 of 16 GB and the job gate refused a declared 5 GB job after its whole
admission window (`SwapFree 611 MB < 3072 MB`, exit 75). About 4.8 GB of that swap was tmpfs pages: files under
`/dev/shm` are swap-backed, and memory pressure pushed finished lanes' scratch there, where it sat cold. Two gaps in
`shm-gc` explained why the hourly collector left it: (1) a tree holding a bare Git repository or unpushed refs is kept
whole by source custody, although most of its bytes were a regenerable `.venv` or test scratch; (2) directories
directly under `/dev/shm` followed only the 48 h stray window, however clearly their lane had ended, and the stray
rule also kept the custody-guarded ones whole. The gate itself behaved as designed (`gate_admission_rules_adr.md`).

Decision. (1) A tree kept because source custody found work kept nowhere else (not one whose custody is unknown)
gives up its regenerable subtrees: directories named in `shm_regenerable_names` (`.venv`, `node_modules`,
`.pytest_cache`, `.mypy_cache`, `.ruff_cache`, `pytest-of-*`; runner-specific names such as a test base temp are added
through `NODE_RETENTION_SHM_REGENERABLE_NAMES`), found by the `FileSystem.find_dirs` port at most six levels down,
outermost only, never inside `.git`, through a link or onto another filesystem mounted in the tree, and at least
16 MiB; the names are validated (no path, `.git` or catch-all glob). The cap pass never reclaims parts: a tree it
reaches for size goes whole or stays. Each subtree goes through the planner's gate
again (idle window of the rule that reached the tree, open file, container mount, running job, socket) and through its
own custody check, so a repository nested in it keeps it, and the applier repeats both just before removal. Bare
repositories, refs, bundles, receipts and evidence beside the subtree stay. A tree held open by a process, of a running
lane, or with unknown custody gives up nothing. (2) A directory directly under `/dev/shm` whose name starts with a
finished lane of the job ledger uses the job-tree window (`shm_idle_minutes`, 120), and one whose name carries a pid
(`<label>-<pid>` or `<label>-<pid>-<suffix>`, the pid directly after the label, 5 to 7 digits up to `pid_max`) that no longer exists uses `shm_dead_idle_hours` (1). Every
other directory keeps the 48 h window. Ownership, symlink, socket, running-job and custody checks are those of the
stray rule. (3) The `HostSwapFreeBelowGateFloor` alert fires when `SwapFree` stays under 3 GiB for 10 minutes, the
floor the gate itself uses; it reads the node exporter, so no exporter or metric code was added (library-first).

Alternatives: deleting a whole custody-kept tree after pushing or bundling its refs elsewhere (the commits were on no
remote; the evidence is not ours to discard); matching `.venv` by name without a custody check of the subtree (a
repository nested in a dependency directory is already a tested custody case); a shorter stray window for every
directory (a read refreshes an atime only once per day under `relatime`, so a reader could be missed; the lane and pid
signals are exact); a `tmpfs` size cap on `/dev/shm` itself (changes every job's behavior and fails writes instead of
reclaiming cold pages); an alert on tmpfs share inside the rule (the node exporter has no per-tree share, the
description names the check).

Consequences: a custody-kept tree stays on tmpfs with its repositories and evidence, and its next run recreates the
venv with `uv sync`. A directory named `<lane>-<anything>` of a finished lane loses its window from 48 h to 2 h, so jobs
that park results there must write them elsewhere; the ledger lane must be known for the shortcut, and an active lane
keeps the 48 h window. A pid-like number in a name (5 to 7 digits) reads as a dead creator: the 1 h window still needs
no open file, mount or running job, and custody keeps any repository work.

Verification: `tools/node-retention/tests/test_shm_regenerable_and_lane_dirs.py` (the cases above, the real
`LocalFileSystem.find_dirs` and `GitCustody` on a bare repository), `tests/prometheus/low-swap-alerts.test.yml` (promtool).
On the node after deployment: `node-retention shm-gc --dry-run` lists the subtrees with reason "regenerable subtree of a
tree kept for source custody"; SwapFree is recorded over 24 h before and after.

## Repeated scans (0.16.2, 2026-12-23)

Context: the CI gate refused jobs on I/O pressure. A process sampler caught `guard` reading `/tmp/frost-shm-relocated-*`,
on the hard disk, at up to 9.8 MB/s while that volume was busy for the whole sample. Two causes were found. A cache owned
by another user failed to prune on each run, and any failed entry cleared the back-off of 0.13.0, so the full plan ran
about every 12 minutes. The custody check followed links in the tmpfs job root into trees that had been moved to disk.

Decision: a failed entry does not clear the back-off; a failure large enough to move the floor is already counted as
reclaimable. Files of another user are not proposed unless this user owns their directory and can remove
them. A link in the job root is reported as skipped and never read.

Alternatives: caching custody results (rejected: a stale result could cover a tree that changed); a longer timer
(rejected: it hides the cause and delays tmpfs collection).

Consequences: relocated trees and the links to them need their own review, because no rule collects them. A failed entry
of 64 MiB or more on the root filesystem still repeats the scan, because removing it could move the floor. Not explained by this change: a burst
at 20:43Z the same day came from a user session, not from these units. Verification: `test_repeated_scans.py`, and the
guard journal and I/O pressure on the node after deployment.

## Single scheduled tmpfs collector

Context (2026-12-28): deployed 0.18.1 has a dedicated ten-minute `shm-gc`
system timer and `guard` also calls `_shm_gc` before checking root-floor backoff.
The dedicated collector started at 12:25:58 UTC and guard at 12:26:02 UTC.
The guard's six-hour root backoff was effective, but does not cover this tmpfs
call. Both paths can therefore repeat custody and process scans. Observed
retained slab in their cgroups establishes accounting, not exclusive causation
of memory pressure; no claim of a leak or recovered capacity follows.

Decision: add the backward-compatible `--collect-shm/--no-collect-shm` guard
option, defaulting to collection for existing direct callers. The supplied
system guard unit selects `--no-collect-shm`; the existing dedicated collector
continues unchanged. Root-only apply and its backoff retain their contracts.
Full six-hour apply retains its broader policy. No locks, coordination database,
new dependency, changed interval or eligibility relaxation is introduced.

Alternatives: removing collection from all guard invocations would silently
change deployments without the dedicated timer. Disabling the dedicated timer
would lose collection while guard is held. A time-based suppression cache could
skip needed runs after failures and introduces another state machine. Keep
explicit deployment ownership instead.

Consequences: the deployment must verify an enabled, active dedicated timer and
a successful completed collection before replacing the guard unit. Deploy runtime
before unit; preserve the old unit for rollback. Before retiring the dedicated
timer, restore guard collection and verify it. This is an operator rollout
precondition, not an automatic health dependency enforced by the CLI.
PR #274's separate shm metrics and failure reporting remain complementary;
resolve its version/CLI/ADR overlap before merging either change second.

Verification: `test_single_collector.py` exercises high root space, low root
space, held backoff, manual compatibility, collection failure and standalone
collection. Unit tests assert the installed command and dedicated cadence.
After reviewed deployment, compare natural timer runs, CPU time, cgroup slab,
swap and PSI. Host capacity stays unapproved until independently measured.

The repository-local staged-path hook previously rejected the existing systemd
instance home (the `%i` segment beneath `/home`) as a hardcoded user home. Within retention's
`deploy/*@.service` templates only, normalize that exact token before checking
the remaining content. Real user paths on the same line still fail; ordinary
services, other directories and malformed specifiers retain the existing check.
The nine staged-Git regression cases in `test_local_path_hook.py` exercise the
actual hook, including its own test source and this ADR. The complete staged
index is also checked before signing. This small change retains its existing Bash entry point and adds
no external mechanism or global policy exception.

### Dedicated collector freshness (0.19.0 review follow-up)

Context: a healthy root guard can publish fresh checks while the dedicated collector
fails. Root `CHECK_FILE` and general prune `RUN_FILE` are not evidence of tmpfs
collection. A successful empty scan is useful work and must refresh freshness.

Decision: publish `node_retention_shm_last_success_timestamp_seconds` in
`node_retention_shm_success.prom` only after a successful non-dry collection,
including a scan with no candidates. Exceptions and failed manifest entries keep
the previous success untouched. Publish the separate last-attempt timestamp and
success gauge in `node_retention_shm_attempt.prom`; a new failure remains visible
even when the preceding success is recent. Guard-only, root and full-apply metrics do
not update either dedicated file. A direct collecting guard uses the same tmpfs
operation and therefore can report its actual collection.

The canonical Prometheus rules configure a 30-minute success-age threshold and
five-minute pending interval. This is completion-to-completion: the service can
run for 15 minutes (`TimeoutStartSec`), then the timer waits 10 minutes
(`OnUnitInactiveSec`) with 30-second accuracy. Thirty minutes exceeds that
25.5-minute envelope and allows scrape/scheduling jitter. Missing success on the
already-configured expected exporter alerts after 30 minutes, including first
installation. Latest-attempt failure alerts after five minutes independently of
age. A success timestamp more than 60 seconds ahead of Prometheus time alerts
after five minutes rather than concealing staleness indefinitely. These values
are declarative alert configuration, not runtime collection throttles.

Publication errors fail the command. An executable crash, service timeout, or
unwritable metrics destination cannot reliably publish its own failure; systemd
failure plus the missing/stale success alert cover those cases. No automatic
second collector is introduced. Inspect service/timer logs, recover the dedicated
collector, or restore the collecting guard before removing the dedicated timer
as in the rollback order above.

Alternatives: updating a single general run metric could let full apply hide
dedicated failures; treating empty plans as no observation misses first boot;
using ten minutes for the deadline ignores service runtime. Separate success and
attempt files retain the existing atomic textfile publisher without a new store
or dependency. PR #274's overlapping metrics require integration review before
the second merge; this change does not pre-approve that integration.

Verification: `test_shm_freshness.py` exercises empty success, failed planning and
failed application, dry run, healthy guard with stale success, and publication
failure. `tests/prometheus/node-retention-and-minecraft-alerts.test.yml` executes
missing/first-boot, boundary, stale-with-healthy-guard, recent-success/new-failure,
future timestamp and healthy-series cases using real Prometheus rule evaluation.

## Released cache compatibility (0.20.0)

Context: after removing the duplicate guard scan, an independent hourly
`jra-shm-gc.timer` remained. Its `gc --apply` command is a collector, not budget
observation. It recognizes released `.agent-cache` trees that retention 0.19.0
did not recognize. Retiring that timer first would lose prompt cache release.

Decision: preserve the canonical JRA wire contract (exact `owner` and `release`
keys; stripped values; last duplicate wins; `release=requested`) through a small
typed boundary. Reuse retention's existing filesystem, job-ledger, liveness and
source-custody ports. No second owner registry or admission implementation is
introduced. `test_jra_cache_parity.py` compares the same twelve fixtures with
JRA's real installed `read_marker`; the fixtures run in hosted CI too.
The existing CI retention job has no configured cross-repository dependency
fetch for private JRA. Rather than add an unverified private package dependency
and its rollout coupling, keep this versioned wire-contract adapter with parity
evidence. A future shared parser package can replace it without changing owner
or collection semantics.

A cache whose owner has any running job remains protected. With an inactive
owner, explicit release removes the age wait; otherwise the existing 24-hour
idle age applies. Both paths retain process references, mounts, source custody,
unknown observation and quarantine protections. Cache candidates do not reclaim
subtrees from a custody-protected cache. The manifest records the parsed marker,
and apply rechecks it and owner activity before removal, including after source
inspection. Added, removed or changed ownership/release keeps the candidate.
Malformed, unreadable or non-regular cache records remain explicit unknowns;
the local reader uses no-follow/no-atime reads and the existing 4 KiB record size.

The gate repository owns the opt-in user preset that retires its hourly timer
only after this compatible release, enabled/active dedicated timer, independent
recent success and stopped legacy service are verified. Keep legacy unit
definitions and rollback. This establishes one **dedicated scheduled** tmpfs
collector; on-demand evaluation, maintenance hooks and the broader six-hour
apply remain. Their existence precludes a claim of one global removal path.

Verify both installed retention runtimes (dedicated collection and broad apply)
against the same reviewed release before retirement, including their unit
ExecStart targets and installed source bytes. Dedicated success alone cannot
prove that broad apply enforces the new owner guard. The on-demand JRA runtime
retains its existing canonical marker behavior.

Stray SHM candidates also capture and revalidate cache markers, preserving their
existing stray windows, ownership and path guards. Quarantine and active cache
owners stay protected. Nonreleased caches retain at least the cache idle window
even when a finished-lane or dead-PID rule would shorten the stray window.

Alternatives: disabling the hourly timer before compatibility loses release
behavior; changing admission defaults or adding locks broadens the scope.
Verification covers release/age boundaries, an owner running elsewhere,
process/mount/source/quarantine guards, changed marker/owner at apply and
malformed local marker types.

### Concurrent disappearance

Observed guard/dedicated interleaving removed a candidate between `exists` and
the root stat. On-demand paths can still produce that interleaving after
scheduler consolidation. For SHM remove-path candidates only, an
`IncompleteTreeError` caused by `FileNotFoundError` naming the exact root is
reclassified as `skipped_missing` only when the injected filesystem's no-follow
`device` probe independently confirms `ENOENT`, and no partial bytes or removed
paths were recorded. Attribute zero bytes to this run. A replacement root,
dangling symlink, permission failure, descendant error or partial removal keeps
its failure status. Existing descendant-change handling is unchanged.

`test_shm_concurrent_absence.py` injects interleavings before both root scans
and checks real `lstat` against removed, replaced-inode and dangling-symlink
fixtures, permission failures and partial removal receipts.

## Scoped Docker maintenance and image identity (0.18.1, 2026-12-27)

**Context.** An ordinary node-retention application overlapped a verified local image import. Its `docker system df`
queried every image, container and volume to calculate a single build-cache value, and remained running for minutes
while storage was saturated. A separate root-floor guard ran at the same time. Its image-prune manifest treated all
dangling images as one aggregate and the Docker data root was on a different filesystem from `/`. The guard removed
an exact recently imported untagged image (10.8 GB), without improving the root filesystem's available space. The
retention manifest and daemon image-deletion event verified the deletion. The image had no tag or container reference
when it was imported. Immutable configuration IDs alone do not create retention custody.

**Decision.** The root-floor guard now plans root-backed paths only, comparing the actual filesystem device rather
than the mount's name. It keeps its existing independent tmpfs collection. When Docker lives on another filesystem,
the guard still evaluates protected-image health, but does not request dangling-image or builder-cache usage or prune
that filesystem. It avoids scanning off-root cache units and does not evaluate the global cache budget during a
root-only run. The manifest records root-only scope and the applier rechecks the actual device before each deletion,
including the selected Docker daemon's current data root. Scheduled `apply` and explicit `plan`/`apply` retain their
broader maintenance scope.

The timed and explicit Docker maintenance obtains only the builder-cache value using
[`GET /system/df?type=build-cache`](https://docs.docker.com/reference/api/engine/version/v1.56/), introduced in
[API 1.42](https://docs.docker.com/reference/api/engine/version-history/). It uses the Unix socket selected by the
same CLI context (including `DOCKER_CONTEXT` taking precedence over `DOCKER_HOST`), with version negotiation and an
explicit error for unavailable, incompatible or malformed answers. API 1.52 introduced `BuildCacheUsage.Reclaimable`
(left out by the daemon when it is zero, which 0.24.2 reads as zero);
older supported responses compute the same CLI total by summing unused, unshared records. No request falls back to
an unfiltered inventory. The existing builder prune command and minimum cache age are unchanged. HTTPX (Encode,
16,185 GitHub stars observed against the 1,000-star threshold, BSD-3-Clause) provides the maintained Unix-socket HTTP
transport and timeout. The Docker Python SDK's public `df()` call does not expose the required type filter, while
the installed Docker CLI exposes no type filter. The application receives the scoped reader through its composition
root and the adapter validates responses using the existing Pydantic dependency.

Each image candidate now contains a full immutable ID and size from its planning-time dangling snapshot. The applier
rechecks protection, current dangling eligibility, and absence of named tags or registry digest references. It never
issues a broad image prune. To avoid deleting an owner's concurrent new tag, it uses a unique local temporary
reference declared in the persisted manifest, tags only the planned image, verifies that binding, and removes only
that reference without force or implicit parent removal. [Docker's removal contract](https://docs.docker.com/reference/cli/docker/image/rm/)
keeps other tags. The result is verified by inspecting the temporary reference and ID. If another owner acquired a
reference or a container prevents removal, the image remains. An interruption may leave the manifest's exact temporary
reference as safe custody. Review the owning manifest and image ID before removing such a reference; unrelated tags
remain outside that recovery. An old aggregate manifest cannot authorize image deletion. Individual removal supplies
no attributable layer-byte total, so the manifest records the exact outcome and the observed shared filesystem
free-space delta separately; the attributed reclaimed-byte total does not invent a value.

When restoring or distributing an image that must survive until use, the owner includes a deterministic local named
tag in the import archive itself. Verify that the loaded tag resolves to the expected configuration ID and that all
required layers match, and use the existing node-specific `protected_image_refs` owner contract for critical
persistent dependencies. An ID-only import followed by a later tag leaves a deletion window. Preserve the source
archive until named custody and the consumer's lookup are independently verified (see also
[zero-replica service recovery](zero_replica_service_recovery_adr.md)).

**Alternatives.** Filtering the CLI summary after a whole-daemon scan retains the observed I/O problem. Filtering
an aggregate prune by image creation date does not protect an old image imported moments ago. Removing a planned ID
directly can delete a single newly added tag; removal by our temporary reference preserves concurrent owner tags.
Global cleanup suspension and shared locks would interfere with independent workers and do not fix the wrong-filesystem
decision. The normal scheduled maintenance remains enabled.

**Verification.** `tests/test_docker_build_cache_usage.py` exercises negotiated current and legacy API responses, the
same-context composition, strict errors and the absence of broad fallback. `tests/test_docker_image_snapshot.py`
exercises exact planned IDs, later arrivals, concurrent ownership, failure custody, and root-guard selection on both
types of filesystem. Native verification uses the scoped read-only Engine request and the existing scheduler's real
resource budget, without a live prune or a whole-daemon comparison during contention.

## Unused tagged images (0.21.0)

2026-12-29, owner lira, review 2027-01-12.

**Context.** Docker's filesystem on a build worker reached 99 % while its scheduled cleaners ran on time and freed
nothing. Each cleaner handled only untagged images: this package by design, the maintenance job by its `until` filter on
dangling images, and an older host script only when more than 50 containers were stopped. No mechanism owned tagged images
that nothing uses. A pressure-based replacement of the host script had been installed on one other node only.

**Decision.** This package owns them. `apply` proposes an exact image ID with its exact tags when all of this holds:

1. no tag matches `image_names` of the owner's list ([decision](protected_data_list_adr.md)). `*:retained-*` is part of it: those tags are written by the maintenance job
   ([image retention](deploy_source_binding_and_image_retention_adr.md)) on the newest three images of each repository, and
   on managers on the service images. The two mechanisms stay apart: that job decides what is held, this one removes the rest;
2. no container, running or stopped, uses it;
3. it has a registry digest. An image without one may exist only on this node;
4. the node was watched without a break for the whole age gate, and the image arrived, and was last seen under a
   container, before it: 14 days, or 3 days while the filesystem is at
   least 85 % full. Arrival is the time Docker wrote the image's config file in its store, because `LastTagTime` stays at
   zero for a pulled image and the creation date is the publisher's. Docker keeps no last-use time, so the guard notes the
   images of present containers every 10 minutes (`image-use.json` in the state directory). A gap over 2 hours, or a lost
   record, starts a new watch, so nothing is removed in the first 3 days after an installation;
5. a fresh feed of Swarm service specs exists and neither a current nor a previous spec names the image. A worker cannot
   read specs, so [the feed](open_prs_feed_adr.md) brings them. `PreviousSpec` can hold the same image after a
   configuration-only update; the three retained images of the repository then still hold the previous release;
6. no running or waiting job of the ledger names it by tag, digest, ID or, for `latest`, repository;
7. the repository of every tag still serves the digest, so a pulled image with a local alias stays: asked by this node, or listed by the feed for registries it has no login for.

An unknown answer keeps the image, and `plan` lists the reason. Extra tags go by name and the last one by ID, never with force, so
Docker itself refuses when a container or a new name appears; tags already taken are then given back. A name is
filled again only when Docker says it does not exist, so a newer build keeps it; a name that cannot be given back is reported.
After two failures in a row the remaining images are not tried. An image in an unknown
state is reported as failed and the run goes on. Each removal first reads the
host's `full` I/O pressure and is skipped above 30 %. The manifest holds tags and digests before anything is removed. The
build cache age falls to one day under the same pressure.

**Alternatives.** `docker image prune -a` with a filter knows only the creation date, and cannot see services, jobs or
registries. A second script on the node repeats the condition that caused this. An SSH key from the worker to a manager
gives a build node access to the control plane.

**Consequences.** A service deployed after the last feed is not seen for up to 2 hours, and an extra tag that a build moves in
the instant between its check and its removal is removed with it; both cost a pull or a rebuild. If a removal fails and a
build creates the same name in the instant before it is given back, the name ends on the old image until the next build. Two
guard runs at the same moment can lose one sighting; systemd starts only one, and the cost is one more pull. A removed image costs one pull at its next use. A container that lives between two guard runs is not
noted. Local builds without a digest are never removed here; their owners remove them. `NodeRetentionDockerStillFull`
fires when a run ends and the disk is still above the level. The rest is then protected or in use, or it is not Docker's: the figure is the use of the whole disk.
On a node where Docker holds a small part of the disk, or where the settings switch the image rule off, the condition is still true and only the owner of the other files can end it.

**Verification.** `tests/test_unused_images.py` covers each keep rule, both ages, changes after planning, I/O stops, refused
removals and the adapters. The alert is covered by `tests/prometheus`.

## Reads and forged times (0.21.0)

2026-12-29, owner lira, review 2027-01-12.

**Context.** The tmpfs collector ran every 10 minutes and removed nothing while about 60 finished trees stayed for up to a
week. Idle time was the newest of the last write and the last read, and files 33 to 159 hours old had all been read 2 or 8
hours before. A 48 h window that every scan of the node restarts never ends. One tree held files dated two thousand days ahead
by a test, so its idle time was always zero. Strays with one root-owned file were passed over without a reason.

**Decision.** Once a tree's last write is older than its window (24 h for job trees, 48 h for strays), a read protects it for
`shm_read_protect_hours` (12 h) instead of the whole window. Where the mount records only the first read of a day
(`relatime`), this limit and the 24 h ceiling are at least 25 h, because a later read is not visible. Open files, mounts, running jobs and source custody still protect
it at any age. A read or write time more than 5 minutes ahead counts as the entry's change time, which cannot be set. A stray
the user owns is collected when the files below belong to the user or to root, as its own containers leave them; any other
owner keeps the tree and is listed. A thread past the start of its exit has no links in `/proc`, holds nothing, and no longer
aborts the whole run as an unreadable process. `shm_job_keep_names` holds a job tree by name, with owner and review date in the settings.

**Alternatives.** Ignoring reads would remove a tree that a job only reads between two steps. A shorter window for all trees
would also shorten it for trees still being written.

**Verification.** `tests/test_shm_reads_and_forged_times.py`.

## Runs that free nothing under the floor (0.21.1)

2026-12-29, owner lira, review 2027-01-12.

**Context.** A run that freed nothing while root was under its floor exited 0, so systemd showed a healthy unit on a node
that was running out of space.

**Decision.** `apply`, `guard` and `shm-gc` then exit 3 and print the free space and the floor. The guard does so too while it
holds back a repeated scan. `apply` and `guard` count only space gained on root, `shm-gc` counts the tmpfs it freed.
Exit 1 keeps its meaning, an entry or a check failed, and wins over 3. The metrics are unchanged: they say whether
the collector itself works, and the root floor has its own alert.

**Consequences.** The units show as failed every 10 minutes until root is above the floor; the timers keep running. `shm-gc`
frees tmpfs, not root, so its failure says that the node is not helped, not that the collector is broken.

**Verification.** `tests/test_futile_runs.py`.

## Age of untagged images (0.21.1)

2026-12-29, owner lira, review 2027-01-12.

**Context.** Untagged images without a container went at once. The first plan of 0.21.0 on a build node held a 3.6 GB image that
a running lane had built two hours before and replaced under the same tag.

**Decision.** An untagged image goes 24 hours after the node stored it (`image_untagged_hours`). An unknown time keeps it.
Images with a digest are not untagged for this rule, so none that a service names by digest is a candidate.

**Consequences.** The leftovers of a day of builds stay for that day. **Verification.** `tests/test_untagged_image_age.py`.

## Finished jobs, bounded reads and evidence (0.22.0)

2026-12-29, owner lira, review 2027-01-12.

**Context.** `/dev/shm` held 7.6 GB on a node whose swap was full, about 4.8 GB of it swapped out, and the CI gate refused builds.
Most of it was finished work. Nearly every file of the finished trees had been read within the same seven minutes: one sweep, not a use.
The 12 h read protection of 0.21.0 starts again at every read, so a sweep every few hours still kept a tree for ever. The process that
swept could not be identified: no timer ran then, and the node keeps no record of file reads. Trees whose name does not start with their lane
waited for the 24 h or 48 h limit, although the ledger named their path and showed the job as ended. The trees of failed runs held the only
copy of their receipts and logs that was found, usually under 1.5 MB per tree.

**Decision.**

- Reads extend a tree's life once: by its own window, at most `shm_read_protect_hours`, counted from the last write. A tree with a
  2 h window goes 4 h after its last write however often it is read, a job tree without a ledger row after 36 h, a stray after 60 h,
  and a tree whose recorded creator process is gone after 2 h. Every read still counts for the size cap, for a tree whose lane has a job
  running, and for marked caches, which other lanes use without writing.
- A tree is finished when every ledger job that named its path (`where`, `where_fs`, `workdir`, `tmpdir`) is over and the last one ended
  `shm_idle_minutes` ago. It then has the same 2 h window as a tree named after a finished lane. A job that waits for admission, one that died
  without an end row (its end is unknown), a row without a readable time, and another running job of any lane that named the tree
  leave the tree to the longer limits. `tmpdir` has the same schema check as the other path fields.
- Before a whole tree goes, the matching files at its top and every file of its evidence folders are written to one archive under
  `<ci_root>/tmpfs-evidence`, read back and compared by content. An earlier archive is never replaced, and
  one with the same content is reused. Any failure, and a socket or a link to an uncopied folder among the evidence, keeps the tree and says why. Jobs, mounts and open files are checked again after the copy. The archives follow `evidence_days`.
- Open files, working directories, mounts, sockets, running jobs and source custody keep a tree at any age, as before.

**Alternatives.** Ignoring reads altogether would remove a checkout that a reviewer reads soon after the job ended. Tracing the reader would fix one sweep,
not the next one. Keeping failed trees whole costs tens of megabytes of RAM each for less than 1.5 MB of evidence.

**Consequences.** A checkout that is only read, without an open file or a ledger job, goes 4 h after its last write; `shm_job_keep_names` holds it.
A file outside the evidence patterns is not saved.

**Verification.** `tests/test_finished_jobs_and_evidence.py`.

## Stopped Swarm task copies (0.23.0)

2026-12-29, owner lira, review 2027-01-12.

**Context.** Swarm keeps the last stopped containers of every slot (`task-history-limit`), each with its own writable layer. On a node whose
Docker disk was 98 % full they held about 2.4 GB, 1.35 GB of it in two copies of one service that were 20 minutes old. The hourly
prune acts only above 50 stopped containers and does not look at logs or at the service's state.

**Decision.** A stopped copy goes when all of these hold: Swarm created it; it stopped at least `stopped_task_hours` (1 h) ago; a newer container
of the same service and slot runs on this node, is healthy or has no health check, and has run for `stopped_task_steady_minutes` (10 min);
and the log store holds its first and last line, matched by container id and nanosecond, or it never logged. The state is checked again just before the
removal, which is a plain `docker rm`: it refuses a running container and leaves every volume. The rule needs the name of the Loki service
and is off without it. A copy whose slot moved to another node stays and is listed, because this node cannot see the new one.

**Limits.** Lines that the shipper lost between the first and the last cannot be seen. A log file that was emptied looks like one that was never written.
Files a service wrote outside a volume go with the copy; Swarm drops them anyway at `task-history-limit`, and `stopped_task_keep` holds the copies
of a service that needs them.

**Alternatives.** A lower threshold in the hourly prune would also remove containers people stopped by hand and copies whose logs were lost.
A `task-history-limit` of 0 would drop the copies at once, before the logs are known to be stored, on every node.

**Verification.** `tests/test_stopped_tasks.py`.

## Released tmpfs trees (0.24.0)

**Context.** Fifty-seven finished full test runs left 2.3 GB in `/dev/shm/pc-full-*`, partly swapped out. Each holds a bare copy of the tested
commit without a remote, so source custody keeps it for ever: from the node nobody can see that the commit is stored elsewhere.

**Decision.** `NODE_RETENTION_SHM_RELEASE` holds one JSON record: who released the trees, where the receipts are, when that was checked, an
end date, and for each tree its exact name and tested commit. A named tree goes without the custody check and without a second evidence copy.
These rules still apply: it belongs to this user, no process, container or running job uses it, no job that named it is still open and none of their lanes has a job
running, a detached `HEAD` of its repository is the commit of the record, and nothing in it changed since the check began (`verified_at`), by write time and by change time, both
in the plan and again just before the removal. Reads do not count, because the check itself reads every file.

**Limits.** The tool cannot verify the claim; it is the word of the person who signs the record. That is why only `pc-full-*` names are accepted, no
globs, and a record lives at most 14 days. An invalid record stops every command. The rule can go once the test runner removes its own folder.

**Alternatives.** Widening the allowed roots of the deletion tool on the node was rejected: that guard protects more than these trees. Asking the Git
host from the node would need a credential there.

**Verification.** `tests/test_released_trees.py`.

## Real Git servers (0.24.2)

2026-12-29, owner lira, review 2027-01-29.

**Context.** Source custody accepted any remote-tracking branch as the copy elsewhere, whatever the remote was. Two clones that fetched from
each other, a clone of a bundle inside its own folder, and a clone whose local origin was already gone all passed, so a clean-up run
could remove commits that no server had. Versions 0.17.1 and 0.24.1 answered so for test repositories of each kind.

**Decision.** A commit counts as stored elsewhere when a remote-tracking branch reaches it and every address of that remote is a real server: `https`,
`ssh` or `user@host:path` on another host. Git moves such a branch after a fetch or a push, so no login is needed. The address is
judged after `insteadOf` and `pushInsteadOf`, with the rules of the user who runs the collector, and the push address counts too, because a push also
moves the branch. Local paths, `file://`, bundles, `http://`, `git://`, remote helpers, a remote without an address, `localhost`, loopback addresses and
the names and addresses of this node are not servers. A branch left behind by a removed remote counts for nothing.
`actions/checkout` stores a pull request in `refs/remotes/pull/<number>/merge` or `/head`, below no remote's name. These two refs count as well when
there is a remote, every remote is a real server and none is called `pull` or `pull/...`.

**Consequences.** A finished clone that came from a bundle or a local mirror stays until its commits are on a branch from a server, or a person releases
it. Everything else is judged as before.

**Limits.** The address is what the repository says now. A clone of a bundle whose address was changed to a server afterwards, without a fetch, passes. So does
a branch written by hand below a server's name, as `git fetch /folder main:refs/remotes/origin/x` does. A tag that `actions/checkout` checked out stays
for ever, as before, because no branch reaches it. An ssh alias or a domain name that leads back to this node is not recognised. A server that later lost the branch is not noticed.

**Alternatives.** Asking the server needs a login for private repositories, which these nodes do not hold; without one, every private clone would stay
for ever.

**Verification.** `tests/test_git_custody_real_server.py`.

## Job trees on a disk (0.25.0)

**Context.** The size cap and the hourly windows of the job trees give memory back. A node without a large `/dev/shm` pointed the jobs root at a
folder on its disk. The cap of 8 GiB then removed trees that had been idle for ten minutes, while the disk had hundreds of GiB free.

**Decision.** The memory rules apply only when the mount table says the jobs root is `tmpfs` or `ramfs`. Any other type means a disk. When the
type is unknown, no tree is judged and `shm-gc` fails, so its metric shows it. There, no tree is read or judged while the disk has `job_disk_free_floor_gib` free. Below that, a tree goes when a ledger
job named it or its name gives a lane or a pid, no such job or lane is running, and nothing used it for `job_disk_idle_days`. Source custody, open files, mounts and
running jobs are checked as before. A cache whose owner asked for its release still goes at once. Strays follow the same test of their root.

**Alternatives.** A separate setting for the cap on each node was the first repair; it depends on somebody remembering it. Refusing a jobs root on a
disk would leave those nodes without any cleaning.

**Verification.** `tests/test_job_trees_on_disk.py`.

## Protected data and removal records (0.25.0)

**Context.** Some data is never a leftover, wherever it lies: model weights, a media library, game worlds and saves, container volumes. Until now only
`protected_globs` kept such paths, and a node's own list replaces the default one. And after a removal, the manifest gave a path, a size and a
reason, which does not answer whose tree it was or whether its content exists elsewhere.

**Decision.** What stays is the owner's list, one configuration file for every cleaner ([decision](protected_data_list_adr.md)). The tree walk that
measures a path also looks for listed entries, before it skips a second hard link, so every rule that removes a path sees them: the plan lists the path
with the reason, and the removal step looks again, because data may arrive in between. Pruning of old cache files and of build output leaves such
entries and removes the rest. A stopped Swarm copy is kept when it wrote such a file outside a volume.

Before a tree is removed, a list of every file (path, size, write time) goes to disk, and the manifest entry names that list, the commit and remotes of every
repository in the tree, the lanes that named it and their last jobs. A tree whose record cannot be written stays. User names, passwords
and query strings are cut from remote addresses.

A list describes something that went: when the tree stays, its list is dropped, and once a removal has begun it is kept whatever the result. Old lists
are removed without a list of their own. A repository that Git cannot read is named with the reason. An address that can be read in two ways is not
recorded, because either reading could show a password.

**Limits.** Untagged images and build cache are removed without a look inside; no rule removes a volume. A small weight file committed as a test
fixture keeps the job tree that holds it.

**Alternatives.** Longer default globs were rejected: a node that sets its own list would lose them. Protecting whole cache roots would stop all
cache cleaning.

**Verification.** `tests/test_protected_data_and_records.py`, `tests/test_models_in_caches.py`, `tests/test_removal_record_defects.py`.
