# Append-only encrypted backup of the media disk to Coldline

- Status: accepted
- Date: 2026-12-18
- Implementation: `stacks/main/backup.yml` (services `media-restic-server` and `media-backup`), `stacks/main/configs/backup/media-backup.sh`, alert rules `NodeMediaBackup*` in `stacks/main/configs/prometheus/alert.rules`
- Tests: `tests/test_media_backup_script.py`, `tests/prometheus/media-backup-alerts.test.yml`
- Related: `docs/adr/node_volume_restic_backup_adr.md` (same custody pattern, item 6 left `/srv/media` open for an explicit cost decision)

## Context

`/srv/media` on the storage node holds about 357 GiB (383 GB on disk) of downloaded movies and TV. It sits on the same failing HDD as the Docker root (the logical volume reports uncorrectable reads) and had no copy outside the node. `node_volume_restic_backup_adr.md` excluded it because Standard storage would cost about 11 USD a month.

Decision of the operator, 2026-12-18: "Sí, apruebo el backup de Server Media". Cloud spend stays under 20 USD a month.

Constraints measured on 2026-12-18:

- The node root filesystem is 98 % full (about 1.7 GB free). The restic cache and every temporary file must live on the Docker volume filesystem (`/var/lib/docker`, 79 GB free), never on `/`.
- The source disk is failing: read it at idle I/O priority, with one reader, and never re-read it for verification. The first full read is the goal.
- No running service may be stopped or restarted for this job.
- The uplink from the node to GCS sustained at least 35 MiB/s (a 2 GiB upload took 59 s, including generating the random data).

## Decision

1. A separate restic repository `backups/frost-fang/media` in the shared artifacts bucket, not the volumes repository: different retention (none), different storage class, different key dataset.
2. Coldline objects, written by rclone. restic's native GCS backend has no storage-class option and would store Standard objects (the bucket default). The stack therefore runs `rclone serve restic` (service `media-restic-server`, official `rclone/rclone` image pinned by digest, listening on `127.0.0.1:18094` of the host network) with `RCLONE_GCS_STORAGE_CLASS=COLDLINE`, and restic uses the `rest:` backend against it. The same server runs with `--append-only`, so the repository cannot lose data through this path: `forget --prune` fails against it (verified on 2026-12-18 with a throwaway repository). Locks stay deletable, so concurrent clients and `unlock` keep working.
3. Append-only, no retention. Coldline bills 90 days minimum storage, so deleting or repacking early adds fees without reclaiming money. The script has no `forget` or `prune`. Deleted media stays in the repository; revisit the growth after a year with `restic stats`.
4. Schedule (UTC, busybox `crond` in the `media-backup` service, same image as `volume-backup`): snapshot on day 1 at 05:30, metadata `restic check` on day 2 at 05:30, restore of one small file on day 3 of January, April, July and October at 05:30. They avoid the 04:15 volume backup and the Sunday 05:45 restore check of the volumes repository.
5. Verification without egress surprises: `restic check` without `--read-data` (index, snapshots and tree packs only) and a quarterly `restic restore --verify` of one regular file between 4 KiB and 1 MiB that is older than 30 days, compared by SHA-256 with the file on the disk. A full `check --read-data` is never scheduled (it would read every pack at retrieval plus egress prices).
6. Source reading: `nice -n 19 ionice -c3`, `--read-concurrency 1`, `--limit-upload 24576` (24 MiB/s; the real bound on how fast the disk is read, because its I/O scheduler is `mq-deadline` and the idle class does not throttle there), `GOMAXPROCS=2`, the same I/O pressure gate as the volumes job at the start of a run (host `some avg60` at most 60, bounded wait of 90 minutes), 32 MiB packs, and a read-only bind mount of `/srv/media`. The first full upload takes about 4.5 hours at that rate (357 GiB at 24 MiB/s, uplink measured at 35 MiB/s or more).
7. Placement of state: the restic cache and temporary packs (`TMPDIR=/cache/tmp`) are on the Docker volume `media-restic-cache`, the last-run state on `media-backup-state`, both under `/var/lib/docker`. `TMPDIR` is required and created by the script, so restic never falls back to `/tmp` of the full root filesystem. Nothing grows on `/`.
8. Keys, two per repository, same as the volumes repository: the operational password is created by trust-agent for dataset `frost-fang-media` (added to the operator backup client's dataset claim with `cluster-utils keycloak reconcile-hardcoded-claim`; held in trust-agent custody) and delivered to the Swarm secret source `secrets/node-volume-backup/media_restic_password` on the manager by stdin; the shared recovery password of the workspace backups (held by the operator outside the cluster) is the second restic key. Both were verified to open the repository on 2026-12-18.
9. Encryption: restic AES-256 with Poly1305-AES and scrypt keys, client side. 256-bit symmetric encryption keeps a 128-bit margin against Grover's algorithm; restic offers no post-quantum choice and none is needed for data at rest here.
10. First run: the snapshot is started by hand right after the deploy (`docker exec -d` on the service container, `run` mode), followed by one manual `check` and one manual `restore`, so that every metric kind exists before the alerts are armed. `NodeMediaBackupMetricsMissing` waits two days because the first snapshot records its result only when it ends. Cron has no overlap guard: the lock of restic serializes a second client (`--retry-lock`), and a redeploy or kill during a run leaves no failure record, so the 35-day staleness alert is the catch for that case.
11. Visibility: `node_media_backup_last_run_success{kind}`, `node_media_backup_last_run_partial`, `node_media_backup_last_success_timestamp_seconds` and `node_media_backup_last_duration_seconds` through the node textfile collector; alerts `NodeMediaBackupFailed`, `NodeMediaBackupStale` (snapshot 35 days, check 36 days, restore 100 days) and `NodeMediaBackupMetricsMissing`. Unreadable source files give a saved but incomplete snapshot (restic exit 3): recorded as `partial`, success 0, never as success.

## Cost (card prices, USD; Coldline storage rate from the operator brief, not re-verified for southamerica-west1)

| Item | Basis | Cost |
| --- | --- | --- |
| Storage | 357 GiB x 0.006 per GiB-month | about 2.14 a month, growing with new media |
| First upload | ingress free; about 11,500 packs of 32 MiB at the Coldline write-operation rate | about 0.12 once (bounded to 0.5 if multipart requests are billed) |
| Monthly incremental | new media only | under 0.1 plus storage growth |
| Monthly `restic check` | metadata only, tens of MiB read | under 0.05 |
| Quarterly one-file restore | one range read of one pack | a few cents |
| Full restore, once | 357 GiB x (0.02 retrieval + 0.04 to 0.12 egress) | about 21 (measured egress rate) to 50 (list rate) |
| Early-delete fees | lock files only | negligible |

Expected run rate: about 2.2 USD a month, small against the 20 USD monthly cloud cap.

## Alternatives

- Restic native GCS backend plus a bucket lifecycle rule that moves the prefix to Coldline: the bucket and its lifecycle are Terraform-managed in another repository, objects would sit in Standard until the rule runs, and the rewrite adds operations. Rejected for now; rclone sets the class at upload.
- `restic copy` or `rclone sync` of plain files: no client-side encryption, no deduplication, no integrity check.
- Standard storage: about 8.2 USD a month for the same data.
- Scheduled `forget --prune` with `--keep-monthly`: early-delete fees and repack reads from Coldline on a failing source-adjacent job; no value for media that changes by addition. Rejected (see decision 3).
- Backing up the volumes repository and media in one repository: shares a key dataset and storage class, so Standard objects would have to be rewritten; separate repositories keep both policies simple.
- A Python runner: the job runs inside the official `restic/restic` image that only ships a POSIX shell; a Python runner needs a custom image, which `AGENTS.md` reserves for explicit approval. The same exception as `node_volume_restic_backup_adr.md`; the script is small and its failure paths are tested.

## Consequences

- The media is protected against losing the node or the disk; recovery needs either key and a GCS identity. Restoring everything costs money (table) and downloads from Coldline.
- The loopback server has no authentication: any local process on the node can add objects to the repository (it cannot delete data, and cannot read anything useful without the key). Accepted because only the operator accounts exist on that host; revisit with `--user`/`--pass` through a secret if that changes.
- The storage-worker key can still delete objects in the whole bucket; versioning and soft delete are the only protection against an independent deletion, as in the volumes ADR.
- `/srv/media` stays mounted (read-only bind) inside `media-backup`; the planned disk swap uses `pvmove`, which does not unmount it.
- Deleted or replaced media is never reclaimed from the repository.

## Verification

- 2026-12-18: throwaway append-only server and restic: backup, second backup, `forget --prune` rejected (stack trace, both snapshots intact), `check` passes, locks removable, `key add` works.
- 2026-12-18: repository `backups/frost-fang/media` initialised; the `config` object reports storage class COLDLINE; both keys open it.
- Failure paths are covered by `tests/test_media_backup_script.py` (partial snapshot, exit 0 without a snapshot id, missing repository never initialised, empty source, failed check, failed restore, checksum mismatch) and the alert rules by `promtool test rules`.
- First snapshot and restore results: see the receipt appended below after the first run.
