# Changelog

## 0.25.1

- Fix: the guard and `shm-gc` could write the same metric file at the same moment, and one of them then failed. Each write now has a temporary file of its own.

## 0.25.0

- Protected data: AI models, the Jellyfin library, game saves and Minecraft worlds stay, in the plan and again just before a
  removal. The list is one file for every cleaner, `/etc/homelab/protected-data.json` (source: `tools/shared/protected_data.json`);
  without a valid list nothing is removed. Install it before this release.
- A world stays whole: a folder with a `level.dat` is left alone with everything in it. A stopped container stays when it wrote into a listed folder.
- The list must hold its four groups, and a pattern that could match nothing is refused. Every log names the list in use, and a list error is published as a failed run.
- The image names that never go are in the same file with a reason each; `NODE_RETENTION_IMAGE_KEEP_GLOBS` has no effect any more.
- `node-retention kept` lists the old copies that only this list keeps, as JSON, for the owner to decide.
- Job trees on a disk: the size cap and the hourly windows apply only when the jobs root is proven to be memory (`tmpfs`). On a
  disk, a tree goes only under `NODE_RETENTION_JOB_DISK_FREE_FLOOR_GIB` (50), after its job is over and
  `NODE_RETENTION_JOB_DISK_IDLE_DAYS` (7) without use.
- Before a tree goes, the manifest names its owners, its jobs, the commit of every repository in it and a list of all its files,
  kept for `evidence_days` in `<ci_root>/tmpfs-evidence`. A tree that cannot be recorded stays.
- One cache or cache marker that cannot be read no longer stops the plan.
- When the filesystem type of a jobs root is unknown, or the mount table can be read in two ways, `shm-gc` removes nothing and fails.
- A repository that Git cannot read is named in the record. The file list of a tree that stays is dropped.

## 0.24.2

- Fix: a commit counts as stored elsewhere only on a remote-tracking branch whose remote is a real server (https or ssh on another
  host). Two clones of each other, a clone of a bundle, and a clone whose local origin was gone used to count, so their unpushed
  commits could go with the folder.
- Fix: a full run no longer stops when Docker has no build cache to free. The daemon then leaves the figure out of its answer, which
  was read as a broken answer.

## 0.24.1

- Fix: on a pytest scratch volume, directories that can never be removed (another name, a link, a live run) are no longer
  read. One unknown directory with a copied tool cache made every 10-minute `shm-gc` run read tens of thousands of files. The
  cap now uses what the volume itself reports as used.

## 0.24.0

- tmpfs: `NODE_RETENTION_SHM_RELEASE` names finished `pc-full-*` trees that a person released after storing their commits and
  receipts elsewhere. They go although they hold a repository copy, unless something uses them or wrote to them since the
  check. A release ends at most 14 days after that check.

## 0.23.0

- Remove the stopped copies that Swarm leaves behind after it replaces a task: at least an hour after the copy stopped, once a
  newer container of the same service and slot has run steadily for 10 minutes on this node, and only when the log store
  holds the copy's first and last line. Volumes stay, and `stopped_task_keep` holds copies by name. Off until `NODE_RETENTION_STOPPED_TASK_LOG_SERVICE` names the Loki service.

## 0.22.0

- tmpfs: a tree under any name goes 2 hours after its last use once every ledger job that named its path has ended or
  was refused, the last of them ended 2 hours ago, and none of their lanes has another job running. Such a tree used to wait for the 24 h or 48 h limit
  when its name did not start with its lane.
- Fix (tmpfs): reads extend a tree's life once, counted from the last write. A sweep every few hours kept restarting the 12 h
  read protection, so finished trees still stayed for ever.
- Before a whole tmpfs tree goes, its small evidence files (reports, logs, receipts) are copied to
  `<ci_root>/tmpfs-evidence` and kept for `evidence_days`. When the copy fails or is too large, the tree stays.
- A path in a ledger row's `tmpdir` counts as named by that job, so it is protected while the job runs.

## 0.21.1

- An untagged image goes only 24 hours after this node stored it (`image_untagged_hours`), and stays when that time cannot be
  read. It used to go at once, although a rebuild leaves the last build of a running lane untagged.
- `apply`, `guard` and `shm-gc` exit 3 when they free nothing (for `apply` and `guard`: nothing on root) while root is under its floor, also while the guard holds back
  a repeated scan. Such a run used to exit 0 and looked healthy in systemd.

## 0.21.0

- Remove tagged images that nothing uses. An image goes only when no container, Swarm service spec (current or previous)
  or unfinished job uses it, its registry still serves the digest, and it is older than 14 days, or 3 days while Docker's
  filesystem is at least 85 % full. `retained-*` tags, local builds and every unknown case stay and are listed with the
  reason. Needs the service image feed of `tools/open-prs-feed` 0.3.0; without it no tagged image is removed.
- Build cache age drops from 7 days to 1 day under the same disk pressure.
- A run stops removing images while host `full` I/O pressure is above 30 % or cannot be read.
- Publish Docker's disk use every 10 minutes and after each run, for the alert "cleaner ran and disk is still full".
- Fix (tmpfs): a read protects a tree for 12 hours only once its last write is older than the window that applies. A scan that
  read every file kept finished trees for ever.
- Fix: a thread caught in the middle of its exit no longer aborts a whole run.
- Fix (tmpfs): a read or write time in the future no longer keeps a tree for ever; the change time stands in.
- Fix (tmpfs): a stray directory with root-owned files of the user's own containers is collected, and one with another
  user's files is listed instead of passed over in silence. New `NODE_RETENTION_SHM_JOB_KEEP_NAMES`.

## 0.20.0

- Honor the canonical JRA cache-marker contract: a released cache with no
  running owner may be collected promptly; otherwise retain its 24-hour
  idle rule. Preserve process, mount, source custody and quarantine guards,
  and revalidate cache ownership and release before removal.
- Treat a concurrently vanished candidate root as skipped with zero attributed
  bytes only after an independent no-follow absence check. Permissions, root
  replacements and partial-prune failures remain explicit.

## 0.19.0

- Publish independent last-successful tmpfs collection metrics, including empty
  collections; preserve the prior success on failures and dry runs. Alert on
  missing or stale collection even when root guard checks remain fresh.
- Treat protected-image violations as failed collection attempts even when every
  candidate removal succeeds, matching the applier's manifest and run status.
- Add `guard --no-collect-shm` for deployments with the dedicated tmpfs collector.
  The supplied guard unit uses it, avoiding a second ten-minute tmpfs collection.
  Manual `guard` retains its existing collection and failure behavior.
- Keep root-floor decisions, six-hour backoff, deletion eligibility and standalone
  collection unchanged. Verify the dedicated collector before activating the updated guard unit.

## 0.18.1

- Fix: request only build-cache disk usage from Docker Engine on the selected local Unix socket instead of inventorying
  images, containers and volumes through `docker system df`. Cache estimation fails explicitly if the scoped API is
  unavailable or malformed; see [the node retention ADR](../../docs/adr/node_disk_retention_adr.md).

## 0.17.1

- Fix (safety): torn rows on one ledger line are counted by their opening brace, so a second row torn before its `ts` needs
  its own proof. Before, an `end` row could hide the torn `start` row of another job.
- Fix (safety): a directory whose row or text names a repository the feed does not cover falls back to the PR number, also
  when its name matches a covered repository. When the name and the row's `repo` disagree, an open PR of either keeps it.

## 0.17.0

- Fix (safety): an old malformed job-ledger row is skipped only when it cannot hide a running job: it is an `end` or
  `refused` row, or a later row ends its job. Before, a malformed `start` row of a job running for more than 48 h was
  skipped and its directory lost its protection.
- Add: PR-tied directories are matched by repository when the ledger row (`repo`), the text (`owner/name#12`) or the name
  (`<repo>-pr12`) says which one and the feed covers it. Setting `NODE_RETENTION_OPEN_PRS_DETAIL_FILE` (default: the
  detail file beside the numbers file). Without that information a number protects in every repository, as before.
- Add: `guard` and `apply` publish `node_retention_protected_images_ok`; the maintenance stack gates its prunes on it.

## 0.16.2

- Fix: a failed entry no longer clears the guard back-off. On 2026-12-23 one cache owned by another user failed to prune
  on every run, so the guard repeated its full scan about every 12 minutes instead of every 6 hours. The run still exits
  1 and reports the failure. A failed protected-image check still clears the back-off.
- Fix: `prune_stale_files` leaves out files of another user in a directory of another user, whose removal always fails.
- Fix: a link in the tmpfs job root is skipped without reading its target. Trees relocated to the hard disk were read
  again by the custody check of each `shm-gc` and guard run.

## 0.16.1

- Fix: an entry removed between the tree listing and its stat (or a subdirectory removed before it is listed) is
  activity, not an incomplete observation: it raises `TreeChangedError` and the tree is kept as in use. Any other read
  error (EACCES, EIO, a missing root) keeps that tree as unknown. In both cases only that tree is kept and the run goes
  on with the others, so one busy job no longer fails `shm-gc` and the guard above the floor (six such failures on one
  build worker between 2026-12-04 and 2026-12-08). At apply time a tree that changes during the removal checks is
  skipped as used instead of failed.
- Fix: each thread of a zombie leader gets its own retry bound (3 reads). A thread caught between running and gone is
  read again on its own instead of restarting the whole pid, so churn in a large thread pool no longer uses up the
  pid's bound; a thread still unsettled after its bound fails closed and the error names `/proc/<pid>/task/<tid>`.
- Tests: a real-kernel test (Linux) with a probe whose main thread calls `pthread_exit` while a second thread holds a
  file: the scan reports the tree in use or fails closed, never unused; a thread caught exiting is read again without
  rereading the process.
- Docs: the ADR records the on-node probe output under the unit's capability set (0.14.3 code: tree in use = False;
  0.14.4: True) and the known limitation for threads that unshare their file table or filesystem context while the
  leader is alive.

## 0.16.0

- Fix (reclaim): a tmpfs tree that source custody keeps (a bare repository, unpushed refs, uncommitted work) now gives
  up its regenerable subtrees. `.venv`, `node_modules`, `.pytest_cache`, `.mypy_cache`, `.ruff_cache` and
  `pytest-of-*` of at least 16 MiB are candidates behind the same idle, open-file, mount and running-job gates as the
  tree, plus a custody check of the subtree itself (a repository nested in it keeps it). The repositories, refs, bundles
  and evidence files beside them stay. A tree whose custody is unknown gives up nothing. Settings:
  `NODE_RETENTION_SHM_REGENERABLE_NAMES` (JSON list; `[]` disables the rule, extend it with runner-specific scratch
  names), `..._DEPTH` (6), `..._MIN_MIB` (16). On 2026-12-22 this kind of tree kept about 4.8 GB of cold swap-backed pages
  and the CI gate refused jobs (`SwapFree` 611 MB).
- Fix (scope): a directory directly under `/dev/shm` whose name starts with a finished lane of the job ledger goes after
  `shm_idle_minutes` (120 min) instead of the 48 h stray window; one that names a dead pid (`<label>-<pid>-<suffix>`)
  goes after `shm_dead_idle_hours` (1 h). Custody, open-file, mount, socket, running-job and ownership checks are unchanged.
- New alert `HostSwapFreeBelowGateFloor` (`SwapFree` under 3 GiB for 10 minutes, the CI gate's own floor), with a
  promtool test in `tests/prometheus/low-swap-alerts.test.yml`. The signal is the node exporter's, no new exporter.
- `FileSystem.find_dirs` port method (`LocalFileSystem`, `FakeFs`).

## 0.15.1

- Append each retention ledger record together with its leading and trailing newline in one local append write. A previous
  partial append stays isolated, the next complete record remains readable, and a short write reports failure.

## 0.15.0

- New rule `build-output`, active by default in `plan`, `apply` and `guard`: in job dirs without Git below the CI job
  and scratch roots, remove `build` and `.dart_tool` of a Dart/Flutter project that has `pubspec.lock`, once nothing in
  the project was written for 48 h (`NODE_RETENTION_BUILD_OUTPUT_IDLE_HOURS`) and at least 32 MiB is removable
  (`NODE_RETENTION_BUILD_OUTPUT_MIN_MIB`). `build/app/outputs` and every APK/AAB stay. Live jobs (ledger, open files,
  container mounts) are kept. The manifest lists every removed path and kept artifact before removal, and the same
  plan is printed to the journal.
- `NODE_RETENTION_BUILD_OUTPUT_ENABLED=false` turns the rule off.

## 0.14.4

- Fix (safety): a process whose main thread called `pthread_exit` while other threads run reads `Z` and its own cwd,
  descriptors and mappings are empty; the scan accepted it as a zombie and returned no paths, so a tree held only by a
  surviving thread could be removed while in use. When a pid's last read shows a zombie leader, the scan now reads
  every live thread under `/proc/<pid>/task` with the same exit, reuse and fail-closed rules; an unreadable `task`
  directory fails closed.
- Tests: a zombie leader with a live thread holding a path, a leader that exits during its own read, a whole zombie
  process, an unreadable `task` directory, a live thread without readable references, a thread exiting mid-read.

## 0.14.3

- Fix: the process scan no longer fails the run when a kernel thread changes scheduler state between two reads of
  `/proc/<pid>/stat`. Identity is the start time only (pid reuse changes it; the state and a kernel worker's command
  name do not identify a task). About a third of shm-gc runs and some guard runs failed this way under 0.14.1.
- A process that exits during the scan (stat answers ENOENT or ESRCH), including a zombie reaped mid-scan, is tolerated
  and keeps the references already seen. A reused pid or an exit in progress is read again, up to 3 passes per pid;
  a pid still changing after that raises `IncompleteProcessScanError` as before.
- `ProcProcesses` moved from `adapters/local.py` to `adapters/proc_processes.py`; the /proc tests moved to
  `tests/test_proc_process_scan.py` and cover exit during the scan, pid reuse and a scan that never settles.

## 0.14.2

- Fix: a container listing (`docker ps -aq`) that exits non-zero, times out or cannot be started now raises
  `MountScanError` like the inspect does; 0.14.1 let `CalledProcessError` or `TimeoutExpired` through (still fail
  closed, but not the documented type).
- The mount inspect runs with `--type container`, so an id never resolves to an image, network or volume.
- Tests: an inspect that exits non-zero with empty stderr fails closed; a listing that fails, times out or cannot be
  started raises `MountScanError`; every inspect call carries `--type container`.
- Docs: the 0.14.1 entry below and the ADR now list exactly which failures raise `MountScanError`, and the ADR states
  that a container created between the mount scan and the removal is still not detected (the earlier ledger and
  open-file checks do not close that window).

## 0.14.1

- Fix: a container removed between `docker ps -aq` and `docker inspect` made the whole inspect exit 1, so the mount
  scan raised and every `guard`/`apply` run (and its tmpfs collection) failed while short-lived job containers came and
  went. The scan now treats only "no such object/container" for an id it asked about as gone, inspects the survivors
  again on their own, and re-lists until no new container appears (a container created during the scan is read too).
  Any other inspect error (other stderr, empty stderr, an id it did not ask about), an inspect that times out or cannot
  be started, or a listing that keeps changing for 5 rounds raises `MountScanError`; a failing or timed-out listing
  itself still raised `CalledProcessError` or `TimeoutExpired` (fixed in 0.14.2). Either way an unknown mount state
  never makes a path deletable.

## 0.14.0

MINOR, not PATCH: besides the fix, every run prints a new grouped skip-reason summary (a backward-compatible
addition to the human output; `--json` is unchanged).

- Fix: the collector's own reads no longer reset a tree's idle clock. The source custody check hashed every tracked
  file with a plain open and ran git, which reads `.git` and every `.gitignore`; on a `relatime` tmpfs that refreshed
  their atimes, so after any run that judged a tree without removing it (a dry run, a `plan`, a tree kept for another
  reason) every later run saw it as "used 0.0 h ago" and the 24 h and 48 h rules stopped firing for another window.
  Hashing now opens with `O_NOATIME` (a plain open only on EPERM for another user's file), and `stats` counts Git
  metadata (below `.git`, the `.git` file of a linked worktree or submodule, `.gitignore`, `.gitattributes`,
  `.gitmodules`) by mtime only. Every keep rule is unchanged:
  open file or cwd, container mount, socket, running job of the ledger, recent write or work-tree read, Git custody.
- Every `plan`, `apply` and `shm-gc` run prints its skip reasons grouped with counts and an example path (the ten
  largest groups, then an "N more groups" line), so the journal says why entries were kept instead of only how many.
- The self-read regression tests fail instead of skipping when `CI` is set and no filesystem records reads.

## 0.13.0

- The guard no longer repeats a full run every 10 minutes when pruning has nothing to free on the floor's filesystem:
  it waits `guard_futile_backoff_hours` (6) or a further `guard_futile_drop_mib` (512) drop. `apply` is unchanged.
- `shm-gc` also collects this user's directories directly under `/dev/shm` outside the job trees after `shm_stray_hours` (48),
  behind the same open-file, mount, socket, running-job and Git custody gates. Files, symlinks and trees with other users' files stay.

## 0.12.0

- Guard and apply run as system unit templates `node-retention-guard@<user>` and `node-retention-apply@<user>` with
  `CAP_SYS_PTRACE` and `CAP_DAC_READ_SEARCH` (ambient, bounded, `NoNewPrivileges`), from the built release venv, like
  `shm-gc@`. The user units are removed: since 0.8.0 the process scan fails closed (`IncompleteProcessScanError` on
  `/proc/1/cwd`) for a plain user, so the root floor was never enforced by them. Measured on frost-fang
  2026-12-02: `plan` as plain user fails, the same run with the capabilities frees 5.4 GiB (root 4.0 to 7.2 GiB free).

## 0.11.4

- Fix (review 5 of 0.11.3): a job ledger row that was valid JSON but had a field of the wrong type (probe R16b: an
  integer `id` on a live job's start row) was skipped silently by the readers, so the live job did not protect its
  dir and plan and apply deleted it. `JsonlLedger.rows` now checks each row against `JobLedgerRow`
  (`domain/ledger_rows.py`): `id` a non-empty string, `pid` a non-negative integer, `event`, `ts`, `who`, `what`,
  `where`, `where_fs` and `workdir` strings, no explicit nulls, and an `event` on every row with an `id`. A bad row
  raises `LedgerRowInvalidError` (a `LedgerUnreadableError`) naming the line and field, never the value, so the plan
  stops and every apply entry fails without deleting. Apply re-reads and re-checks the ledger before each removal.
  Other fields stay free-form; a missing `pid` stays valid (the job counts as running) and a relative `where` stays
  valid (agents write labels there). Old bad rows are skipped only under `ledger_malformed_tolerance_hours`, as for
  unparseable lines.
- Tests: import order in `tests/test_root_floor.py` (ruff I001).

## 0.11.3

- Fix (review 4 of 0.11.2): a stray lock pair at the inbox top still covered any output-only sibling unless a ledger row
  named that exact existing dir, so a row naming a vanished sub-dir or a file inside it, a row in another case, or no
  row at all left the whole inbox a candidate with no owner notice. Three rounds of inferring custody upward had the
  wrong shape, so the step-down now uses an allow-list. The only `ci-job-ended` candidates are existing dirs that a
  ledger row names exactly (normalized, case-sensitive, reached through no link, below a configured root and not a
  configured root itself) and that hold custody of their own: a Git work tree or bare repository at that path, or a
  lock file beside its manifest at that path's top. A named dir with a named path below it that does not qualify is
  not a candidate either. Everything else under the child dir (the dir itself when no row names it, siblings, loose
  files, vanished, file or differently cased paths) is kept and reported in one owner notice that lists the reasons.
- `WalkTreeProvenance` judges only the path itself: a repository or lock file in a sub-dir is that sub-dir's custody.
  A missing path, a file or a link has none. The 0.11.1 grouping heuristic, the 0.11.2 recursive walk,
  `TreeProvenance.unproven_entries` and `Candidate.job_paths` are removed; apply re-checks the candidate's own custody.

## 0.11.2

- Fix (review 3 of 0.11.1): the per-entry custody check reached only the direct sub-dirs of a container, so the same
  bypass worked one level deeper (`inbox/batch/{r019 locked, r020 output only}`), and a stray lock pair at the
  container top or a loose `.tgz` beside a locked checkout still made the whole inbox a `ci-job-ended` candidate with
  no owner notice. `WalkTreeProvenance` now applies one recursive rule to every entry beneath the dir: a directory with
  a Git work tree or bare repository at its own top is covered whole; one with a lock pair at its top is covered whole
  except a path a ledger row names below it, which is judged on its own; any other directory is a container, covered
  only when each entry in it is. Loose files, links and dependency dirs at a container top are unproven, so every
  ancestor of them is kept and reported to its owner (`TreeProvenance.unproven_entries` now holds paths at any depth).
  Empty dirs hold nothing and do not block; containers nested deeper than 64 levels are unknown custody and kept.
- `TreeProvenanceProbe.inspect` takes the ledger paths (`job_paths`); the step-down records them on the candidate
  (`Candidate.job_paths`) and apply re-judges with the same boundaries.

## 0.11.1

- Fix (review of 0.11.0): a directory that groups job checkouts, such as `decision-inbox` missing from `ci_job_roots`,
  was judged as one tree, so a single checkout with a lock file made it reproducible and checkouts without custody
  could become `ci-job-ended` candidates with no owner notice. Two rules now close it, both fail closed:
  a child whose ledger rows all name paths two or more levels below it is a grouping dir, never a candidate, and is
  reported as an owner notice; and `WalkTreeProvenance` requires custody for every top-level entry of a tree whose own
  top level holds no Git work or lock file (`TreeProvenance.unproven_entries`; a tree with a lock file or repository at
  its top level is still judged as one tree). Apply repeats the second check.
- The unmet-floor hint interpolates the real base gate instead of "14-day".

## 0.11.0

- Source custody for the root floor step-down: a ledger-ended CI job dir becomes a `ci-job-ended` candidate only when
  `SourceCustody` finds no Git work kept nowhere else and `TreeProvenanceProbe` finds Git work or a dependency lock
  file outside dependency directories. Unobservable custody keeps the dir. A dir with neither is never pruned: it is
  reported as an owner notice (plan, manifest, ledger `end` row fields `owner_notice_paths` and `owner_notice_bytes`, and
  the gauges `node_retention_owner_notice_paths` and `node_retention_owner_notice_bytes`). Apply re-checks both before
  removal (`skipped-unpreserved-source`, new `skipped-unreproducible-source`).
- A lock file counts only as a non-empty regular file beside its manifest outside dependency, vendor and cache
  directories, and `.git` only as a real directory or gitfile. Apply re-reads the job ledger after the checks. A failed
  run publishes no notice gauges.
- Breaking for embedders: `Ports` without a `provenance` adapter now takes no ci-job dir (unknown custody), and
  `FloorStepDown` takes the owner-notice list. `cli` wires `WalkTreeProvenance`.
- An empty `floor_step_days` is named in `floor_unmet_reason`, so a disabled step-down shows in the plan instead of
  looking like a policy with nothing to take. The example environment lists `decision-inbox` as a job root and keeps
  the 3 and 1 day steps.

## 0.10.0

- Source custody runs no git command that converts work-tree content, so repository-named clean and process filters
  never execute: git lists the index, HEAD tree, untracked names and commits, and the collector hashes the bytes.
  Dependency directories are searched for repositories, index flags do not hide edits, and apply keeps a tree
  written during its custody check. Content that autocrlf or LFS would rewrite now keeps the tree.
- tmpfs job trees: a tree holding Git work kept nowhere else (uncommitted or untracked changes, commits, tags or stashes on no remote-tracking branch) is never collected, under any rule including the cap; unknown custody keeps the tree. Bare repositories and repositories nested under ignored directories count; apply re-checks custody before removal (`skipped-unpreserved-source`). Git runs with repository-configured commands disabled and, on Linux, without inherited capabilities (`setpriv`). Breaking for embedders: `Ports` without a `custody` adapter now collects no tmpfs tree.
- New system units `node-retention-shm-gc@<user>.service`/`.timer`: tmpfs collection every 10 minutes, independent of the user guard/apply timers, with `CAP_SYS_PTRACE` and `CAP_DAC_READ_SEARCH` for complete process and tree observation.

## 0.9.0

- Add a correlated pressure-window CLI for admission, with explicit unknown and refusal outcomes; the result is not an aggregate reservation.

## 0.8.0

- Refuse incomplete candidate-tree measurements instead of silently skipping vanished or inaccessible entries. Planning fails explicitly; apply records a failed entry and does not delete that candidate.
- Refuse process scans when a cwd, executable, descriptor or memory map is inaccessible, instead of treating unreadable references as absent. This may defer retention until a complete authorized observation is available.
- Add read-only `inspect-handles` diagnostics: lsof warnings, contradictory output and unverified namespace coverage return unknown, never permission to delete.

## 0.7.1

- Deploy units set `UV_LINK_MODE=copy`; the documented upgrade rebuilds existing environments with `UV_LINK_MODE=copy uv sync --frozen --reinstall`. A 0.7.0 environment held symlinks into the shared uv archive; after its archive entry disappeared, imports and scheduled retention runs failed. The caller that created the symlinks is unproven.

## 0.7.0

- Pytest scratch volumes: `pytest_scratch_roots` (for example the `/ps` LV behind `HEADLESS_PYTEST_SCRATCH_ROOT`) are
  swept for `run-<pid>-<random>` directories. A dead pid goes after `pytest_scratch_dead_hours` (2 h) idle; while the
  root holds more than `pytest_scratch_cap_gib` (4 GiB) dead runs go oldest first after 15 min idle; a live pid and any
  other name (owner unknown) are kept. The pytest plugin keeps a failed run's directory on purpose and a killed run never
  cleans up, so on frost-fang the 5.9 GB volume had filled with dead runs (2.3 GB of 11-21 agent-skills suite runs) and
  every new run failed with `ENOSPC`. The 10-minute `shm-gc` guard judges the roots too.

## 0.6.0

- Count toward the `/` floor only candidates on the floor's own filesystem (`st_dev` of `root_mount`); Docker
  images and build cache count only when Docker's data root is on `/`. On frost-fang the floor had been violated
  for 12 days while every apply freed about 0 bytes on `/`: its only candidates lived on a separate Docker volume and the `/tmp`
  volume. Tool caches off `/` are no longer taken for the floor once the budget holds.
- Root floor step-down: while `/` stays under its floor, direct child dirs of `ci_job_roots` and
  `ci_scratch_roots` that the job ledger names, whose jobs all ended 3 days ago (then 1 day), untouched as long,
  on `/` and not tied to an open PR, become `ci-job-ended` candidates, oldest first, until the floor is met. Dirs
  the ledger never names are never candidates. Open PRs come from `open_prs_file`; unknown means every PR-tied dir
  is kept.
- tmpfs trees: a deferred (waiting) job no longer keeps its lane's idle trees, the placeholder lane `unspecified`
  owns nothing, and a tree whose gate `.agent-job` record names a creator pid that is gone goes after one hour idle
  (read with `O_NOATIME`, so the scan is not a use).
- A Docker data root that is a symlink is judged by the device it points to; scratch roots named in `ci_job_keep_names` (the evidence store) are not step-down roots; an open-PRs file dated in the future is unknown.
- Plans report `root_reclaimable_bytes`, `floor_step_days` and `floor_unmet_reason`.

## 0.5.1

- Configure the cached ephemeral environments of each uv cache (`environments-v2`) as cache roots in the node
  example: a uv cache written every hour never passed the 24 h gate as a whole, so on frost-fang 7 GB of idle
  environments stayed on a root filesystem at 94 percent while the guard reported nothing left to prune. Each
  environment idle 24 h is now a least-recently-used candidate when the floor or budget needs it; uv rebuilds it
  from `archive-v0` without a download.
- Count a cache unit nested in another unit once and never plan both: the nested environments go first and
  the cache holding the archive is skipped. Regression tests added.

## 0.5.0

- Collect idle tmpfs job trees of finished lanes: idle time (120 min) with no running or deferred job in the lane,
  a 24 h ceiling for any lane, and an 8 GiB cap that evicts the oldest idle trees first; trees in use are never
  candidates. New `shm-gc [--dry-run]` command; `guard` runs it on every tick; each removal writes a ledger note
  with the manifest.
- Skip malformed job-ledger rows older than 48 h (`ledger_malformed_tolerance_hours`) instead of failing every
  run: three legacy rows had stopped all retention for five days. Recent or undated malformed rows still fail
  closed.

## 0.4.0

- Add the typed, read-only `node-retention-report` CLI with indexed process and
  container observations, original-job deadline enforcement, bounded worker
  cleanup and explicit partial/unknown outcomes.
- Reuse the configured canonical ledger publisher; retain owner/age/live/dedup
  policy and keep deletion and admission behavior unchanged.
- Publish completed findings incrementally before further inventory reads;
  preserve structured names, complete process paths and measured tree identity.
- Add native/behavioral/failure/boundary regressions and source-aware uv cache keys.
