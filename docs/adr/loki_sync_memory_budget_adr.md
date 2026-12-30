# ADR: Loki sync concurrent transfer memory budget

Date: 2026-12-26

## Context

The Loki primary remains local. The sync service copies immutable files to the disaster-recovery object store every 30 minutes and maintains a second local warm copy every five minutes. See [Loki backup and warm copy](loki_local_primary_backup_adr.md). These independent schedules intentionally overlap, including object-store copy at minute 37 and replica sync at minute 40.

An observed overlap on the storage manager exhausted the existing 256MiB service cgroup budget without an OOM. The charged memory was 268,111,872 bytes against a 268,435,456-byte limit, including approximately 177–180 MB of slab. During a 10-second witness the cgroup incurred 94,880 file refaults (approximately 371 MiB), 388,239,360 bytes of storage reads, 2,180 major faults and 2,623 memory-limit events. The cgroup I/O full pressure reached 34.12%. This is direct evidence of reclaim and re-reading under an insufficient cgroup budget. It does not establish the complete unconstrained working-set size. The host was also running near its existing swap capacity.

## Decision

Size the official, existing rclone service for two concurrent metadata walks with a **1G charged-memory limit and 512M memory reservation** (initial source canary). The prior cap fits neither the observed slab plus both active processes nor useful file cache. A fourfold cap provides space for this measured metadata and a substantial additional cache working set. The reservation makes half of that budget visible to Swarm scheduling. The canary must establish the actual peak and host effect before it is treated as a measured final sizing.

Swarm exposes no supported per-task swap maximum, as documented in [memory and swap budgeting](2026-10-11-memory-swap-budgeting.md). The runtime can allow swap equal to the 1G resident limit, an implicit and uncontrolled allowance distinct from the resident budget. Require a positive host capacity check, verify the task's `memory.swap.max` and current swap, and reject a rollout that shifts the refault pressure to sustained host swap-out. No host or daemon tuning is included.

Keep the existing 0.5 CPU limit, 0.05 CPU reservation, rclone image, source mount, schedules, independent targets, credentials, retention, write-only object-store access, and warm-copy semantics. The change adds no cross-target queue or lock. The existing incremental copy already uses `--no-traverse`; do not switch to recursive fast listing without a comparable measured benefit. Rclone documents the memory tradeoff of recursive listing and the destination traversal behavior in its [copy documentation](https://rclone.org/commands/rclone_copy/) and [performance options](https://rclone.org/docs/). The Docker [Compose deploy specification](https://docs.docker.com/reference/compose-file/deploy/) defines separate limits and reservations.

## Alternatives

- Serialize the two legitimate schedules or skip overlapping work. Rejected: this changes recovery-point behavior and hides the charged-working-set cause.
- Change transfer/checker concurrency or list mode. Deferred until measured application allocation shows that it, rather than kernel metadata reclamation, is the dominant remaining problem. The current source already avoids destination traversal for incremental copies and bounds the transfer/checker counts.
- Remove the memory limit entirely. Rejected: the service shares a storage manager with stateful services. A measured, explicit reservation and limit are preferable.
- Retention reduction or cache deletion. Rejected: the backup and warm-copy history remain required.

## Consequences

The reserved memory rises by 480M; peak charged allowance rises by 768M. Swarm can therefore refuse placement if the storage manager lacks reservation headroom. The service is updated independently with its existing stop-first and rollback policy. Coordinate a window after independently verifying that both sync targets have a fresh successful run and no active transfer will be interrupted. No data volume is replaced and no backup schedule or credential is modified.

## Verification

1. Validate the Compose contract, signed source and independent review/CI. Confirm the previous exact service revision and image remain available for rollback.
2. Check actual node RAM, scheduler reservations, swap, device latency, and active syncs before applying through the canonical deployment command scoped to this service. Record task identity and the old/new `memory.max`, `memory.swap.max` and reservation.
3. Observe at least two equivalent object-store/replica overlap windows and one full run of each target. For comparable 10-second intervals collect `memory.current`, `memory.stat` file/slab and refaults, `memory.events` max/OOM, `memory.swap.current`, host swap-in/out, cgroup and host I/O PSI (some/full), and device read bytes/await. Compare with the baseline above. Acceptance requires no sustained memory-limit/reclaim loop, materially lower refault/read and I/O pressure, no OOM, no increase in sustained swap-out, both targets successful within existing cadence and no loss of log data or query coverage. Treat a successful deployment alone as an incomplete canary.
4. Check existing Prometheus textfile run-success/freshness signals and a bounded primary/replica/object-store verification using existing approved readback mechanisms. Preserve the current 90-day primary retention and backup access boundaries; record before/after measurements and the verified service outcome.

## Rollback

Revert this change through the normal reviewed workflow, merge the previous exact service definition (`memory: 256M` limit and `memory: 32M` reservation) into `origin/main`, and fetch the reviewed source before redeploying only the sync service after its active operations are settled. The canonical [deployment-source gate](deploy_source_binding_and_image_retention_adr.md) checks the reviewed source and remains enforced during rollback. Preserve source store, backup and replica content. If the 1G canary proves insufficient or causes sustained swap pressure, inspect its bounded metrics and revise the source budget or transfer mechanism instead of repeatedly restarting it.

## Addendum 2026-12-29: the replica server

`loki-replica`, the WebDAV server that receives the warm copy, was sized at 192M in October, when the store had 14,500 files. It now
has 118,000 in 28,000 folders. The server keeps the listing of every folder it has read, so its memory grows with that number. The
kernel stopped it six times between 23 and 29 December, twice just after the daily check at 05:00, which lists the whole store.
Swarm started it again each time and no copy was lost.

- **Decision:** a limit of 512M, a reservation of 192M and `GOMEMLIMIT` at 320MiB. CPU, image, command and schedules stay.
- **Measurement:** the same image and command served 112,000 empty files in 28,000 folders to one client, three full listings per run.
  With the old target of 150MiB and a container limit of 1G the peak was 391 MB, 140 MiB of it live in the process. With the new
  values (320MiB, 512M) the server finished all three listings with a peak of 281 MB. The limit is the higher peak plus 25 %.
- **Why the Go target rises too:** the live part was close to the old target, which leaves the garbage collector little room.
- **Not measured:** other numbers of files, several clients at once, and the CPU cost of the old target.
- **Growth:** retention is 90 days and the store began in October, so the number of files levels off in January. If the server is
  stopped again, measure at the new number of files before raising the limit.
- **Alternative:** a recursive listing in the check would not help, because WebDAV has none; the server reads each folder either way.
- **Verification:** no new `oom-kill` of the container in the kernel log after the check at 05:00, and `loki_sync_last_run_success` at
  1 for the check of the replica.
