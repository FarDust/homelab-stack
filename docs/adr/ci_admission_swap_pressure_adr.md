# CI admission: full swap versus memory pressure

Status: rolled back on 2026-12-01. The patches in this record are kept as evidence and review input. A separate correction by the admission owner supersedes them; apply nothing from this record.

## Context

The admission helper refused every non-light job while free swap stayed under a 32 MiB floor. In the observed windows swap was full while memory PSI was near zero, swap-in was a few pages per second and available memory was above 10 GiB. Swap held parked pages, a large share of them from retained tmpfs trees and idle services.

## Decision that was tried

`cold-swap-pressure.patch` removes the floor. Below the nominal 3 GiB SwapFree figure it refuses on swap-in of 1280 pages or more in 5 s, or on headroom after the job under 3 GiB; the memory PSI and swap-out checks stay. It also raises `oom_score_adj` to 500 in the admitting shell, and `docker-shim-oom-score.patch` does the same for job containers.

## Verified defects

- `lanes_admit` raises the score of the calling shell before deciding. A refused call leaves that shell, and every later child, at 500.
- Headroom and memory PSI are sampled before several blocking samples, including the added 5 s swap-in sample. The measured headroom value was about 11 s old at the decision. The earlier helper already carried part of this delay.

## Installed bytes and rollback

The installed helper had SHA-256 `2d29557a08cbcd6b43583db9ea586a34bcf6fc15a99a5befe3700d6490d39d6d` and the shim `7d5cad418704956cf203914c8cfa55185f401bd4b5148f329b34c4b59ccfb968`. The owner restored the preimages `28f1c6cd8b883fc96f2b319a824f6fdaa8f6441983b5f400340d2e8ecfa7b542` and `488ba87531bcd482cc8d8bfa3ca2305629408b3abc4bea178a092c3f5f4770b4` about one hour later.

The recorded gate patch differs from the installed helper in one line group: the human-readable gate description is extended by an added assignment instead of an edit of the original line. Its result, `b5c92134487f5c1cf4760d15099c63fd20f89fd3eacec4f989333420e06630cb`, was tested and was never installed.

## Alternatives and consequences

Raising or lowering the floor keeps occupancy as the signal. Restarting services or disabling swap to empty it affects running services. A correction needs signals sampled immediately before the decision, an out-of-memory preference scoped to the job's own processes, and a reservation shared by concurrent admissions, which this change did not provide.

## Verification

`tools/node-retention/tests/reporting/test_cold_swap_admission.py` passed 16 cases and the host gate self-test passed 31 checks against each of the two candidates. Those tests did not cover the two defects above. The patch-chain and candidate cases need privately captured inputs through `TEST_CI_COLD_SWAP_PREIMAGES` and `TEST_CI_COLD_SWAP_GATE`, and skip without them.
