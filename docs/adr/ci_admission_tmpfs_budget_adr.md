# CI admission: account for pre-staged tmpfs jobs

## Context

A job's working directory may be created and populated before admission. Its existence does not show that the job's subsequent tmpfs growth has been reserved. A legacy admission check skipped its tmpfs allowance when that directory already existed. A separate `df | awk` pipeline could report an empty or misleading usage value when `df` failed.

## Decision

Apply the existing non-light growth allowance whether or not the working directory exists. Require a successful `df` and a non-negative bounded decimal usage value before admission; use the same observation for the decision and ledger evidence. Keep existing limits and the light-job contract unchanged.

The recorded host-config patches are relative to an independently captured legacy helper, not a claim that the complete helper is maintained in this repository. The first patch requires preimage SHA-256 `d5311133881442ae89a7e9b75319e63b17c79d4765f7018fb3694025d36b4ffd` and produces `36778a1d75095ca7c8b358a39199acece8869d1f115cda156f3c98a745fe6d3d`. The second requires that intermediate and produces `28f1c6cd8b883fc96f2b319a824f6fdaa8f6441983b5f400340d2e8ecfa7b542`. These identities bind patches to reviewed bytes; a different deployment requires its own comparison and review.

## Alternatives and consequences

Treating a pre-existing directory as a reservation leaves later allocations unaccounted for. Removing the allowance or widening the host budget hides that problem. The allowance is an estimate, not an enforced per-job cap or an atomic reservation among concurrent callers. This change does not validate all other resource signals, prove ledger integrity, or resolve retention or root-disk capacity. Existing processes that sourced the old helper retain it until they start a new shell.

The complete helper remains a legacy shell exception. The target is a typed admission package with a thin launcher and independently verified concurrency and ledger semantics; these patches do not claim that migration is complete.

## Verification and rollback

Run `tools/node-retention/tests/reporting/test_existing_dir_reservation.py` on Linux with `TEST_CI_ADMISSION_GATE` pointing to the reviewed patched helper and `TEST_CI_ADMISSION_PREIMAGE` to the reviewed preimage. The tests exercise pre-extracted directories, an over-budget refusal, failed or invalid usage observations, wrong preimages, reversed patches and the exact patch-chain hashes. The preimage and complete helper are not published here, so these integration cases skip when their inputs are absent. Run `bash -n` and independently review before adoption. For rollout preserve owner/mode and the exact previous helper, recheck the live preimage as the named deployment owner, and replace on the same filesystem. Confirm a new shell's expected admission decision and ledger outcome. Restore the checked preimage for rollback, and record any remaining old shells. Atomic rename does not by itself provide compare-and-swap or crash durability.
