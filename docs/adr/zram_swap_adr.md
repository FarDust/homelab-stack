# Compressed swap in memory on the build worker

Status: **proposed**, 2026-12-30. Not applied. The operator decides.

## Context

The build worker has 32 GB of memory and 16 GB of swap on the SSD that also holds `/`. Jobs, services and a game server stop for seconds when memory
stalls, and the node drops off the overlay network. Per minute, 2026-12-29 18:30Z to 2026-12-30 06:15Z (stall = memory PSI `full` at 8 % or more):

| Swap free | Minutes | Stall minutes |
| --- | --- | --- |
| under 100 MB | 114 | 11 |
| 100 MB to 2 GB | 370 | 12 |
| over 2 GB | 215 | 0 |

Stall minutes write about 3 MB/s to swap (median), calm minutes 0. This is a match in time over one night, not proof of the cause.

zswap is on at runtime ([memory budget ADR](hdd_node_io_budget_adr.md)). It holds 2.4 GB of pages in 0.5 GB of memory, but every page still occupies a
slot of the 16 GB on the SSD. It saves reads and writes; it does not add room.

## Decision (proposed)

A 6 GB zram swap with zstd, used before the disk swap, with zswap off. It adds room that needs no SSD.

- systemd's own `systemd-zram-generator` 1.1.2 from the Ubuntu archive (MIT, 832 stars; it passes the library rule as a first-party project).
- That version has no option for a memory cap, so a drop-in sets `mem_limit` to 3 GB.
- Files and steps: `host-config/zram-swap/README.md`.

## Consequences

- Cost: 1.3 to 2.3 GB of memory when full, at the measured ratios of 4.6 overall and 2.6 for job files, plus processor time. The game server's pages compress
  8.3 to 1. These ratios come from pages in zswap; pages already on the SSD could not be measured.
- That memory is missing when memory is short. The lowest `MemAvailable` in the window above was 4.4 GB.
- When the cap is reached, the kernel cannot store more pages in zram and logs write errors for the device; those pages stay in memory.
- Pages already on the SSD stay there until they are used, so the disk swap empties slowly.
- The CI gate reads total free swap. Its minimum rises by the same 6 GB first; otherwise it would admit more jobs and use up the gain.

## Alternatives

1. Keep zswap and turn its shrinker off. More pages stay in memory, but each still needs a slot on the SSD.
2. zram behind zswap. Every page would be compressed twice.
3. More swap on the same SSD. It adds load to the disk that stalls.
4. Swap on another disk. It is the lasting answer to the shared SSD, but needs a new disk layout.
5. Hold jobs after a stall. It slows the work and leaves the cause.

## Verification

- Done, 2026-12-30, in a throwaway `ubuntu:24.04` container on another node: the packaged generator 1.1.2-3 reads `zram-generator.conf` and creates
  `dev-zram0.swap` with 6144 MB and priority 100; `systemd-analyze verify` accepts the unit with the memory cap.
- Not done: the zram module, the swap device and the cap were not tried on any node.
