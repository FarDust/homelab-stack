# Correlated pressure at CI admission

## Context

A full swap device may contain cold pages while memory remains available. The previous fixed free-swap floor rejects useful small jobs even when active swap-in/out, PSI and disk latency are low. Conversely, checking swap-in five seconds after swap-out while reusing old PSI and latency values can admit from incompatible observations. The node observed actual swap-out bursts despite high MemAvailable; occupancy alone is not evidence of pressure or safety.

## Decision

The non-light admission patch applies to the exact reviewed `28f1c6cd8b883fc96f2b319a824f6fdaa8f6441983b5f400340d2e8ecfa7b542` gate. A typed Python sampler captures swap-in/out and all configured block-device counters at both ends of one five-second window (capture skew at most 0.5 seconds), then reads PSI, memory headroom and tmpfs capacity. A valid zero-I/O interval is zero await; missing devices, malformed observations, counters that decrease, an invalid interval and late samples are unknown and fail closed. The gate applies existing class-specific thresholds plus a reviewed swap-in threshold and cold-swap headroom. The check must be fresh immediately before the start ledger write. The existing scope and OOM policies are unchanged.

A pressure pass is not an admission grant or an aggregate reservation. The current ledger cannot guarantee concurrent future tmpfs, cgroup or Docker memory reservations; that independent issue remains open. Light jobs keep the existing contract and do not acquire these checks. Existing sourced shells keep their loaded gate until they end.

## Provision and rollout

A named node owner provisions the initial package before changing the gate. From a clean checkout of the canonical repository, verify the release tag with `git verify-tag --raw node-retention-v0.9.0` and require a valid signature by the approved agent primary fingerprint from the private operations record or its verified signing subkey. Confirm `git rev-parse node-retention-v0.9.0^{}` equals the reviewed merged release commit and that this tag is the intended release. Generate the archive from that verified tag using `git archive node-retention-v0.9.0 tools/node-retention`, hash it locally, copy it, and independently compare the remote hash to that locally generated archive. Preserve tag verification output, commit, local and remote hashes, and the extracted tree comparison as a durable receipt. A checksum alone is not release authentication.

Extract into a new uniquely named durable staging directory and keep its project root, `uv.lock` and `src` tree. Build its environment with `UV_LINK_MODE=copy uv sync --frozen --project <staging-project> --reinstall`, check `uv run --frozen --project <staging-project> python --version` reports at least 3.12, and verify `.venv/bin/node-retention-pressure --help`, interpreter and imports. Confirm its runtime dependencies do not resolve into the shared uv cache. Keep the verified release directory at its permanent immutable path, including any path referenced by its console-script shebang. For the initial install only, create `$HOME/node-retention-pressure` as a symlink to that directory when the name is absent; recheck owner, symlink target, archive/tree hashes, interpreter and entrypoint from the canonical path. Future upgrades require a separately reviewed atomic staged symlink switch with the old release retained; do not run `uv sync --reinstall` in place while an invocation may use it.

Install and verify the package before switching the gate. Recheck exact gate preimage hash and syntax, retain its bytes and metadata, and install the reviewed patch atomically for new shells under a named owner. Exercise a fresh shell and ledger, including refusal and unknown paths, before declaring rollout complete. Install both package and gate only after the release's signing, CI and review gates pass.

Rollback restores the preserved gate preimage for newly sourced shells. Keep the pressure package in place until no existing gate invocation can reference it. No retention timer is enabled by this change.

## Alternatives and consequences

An extra independent swap-in sleep with earlier PSI and disk readings was rejected because it allows stale evidence. Keeping the absolute free-swap floor was rejected as the permanent policy because it mistakes occupancy for pressure; the historical floor remains the rollback policy. Counter observation is bounded and point-in-time, not an atomic host snapshot or a reservation. Additional sampling increases admission latency, and unreadable required telemetry reduces availability rather than silently allowing a start. The shell patch is a compatibility integration for the existing helper; numerical rules and platform observation live in the tested Python package.

## Verification

Run the pressure domain, adapter and CLI tests and `tests/reporting/test_correlated_pressure_gate.py`. Set `TEST_CI_ADMISSION_GATE` to the retained exact baseline on Linux to test that the published patch reproduces the pinned candidate and exercise pass, refusal, missing/invalid output, timeout and stale results without writing a production ledger. Verify the node's actual `jra-ledger` preserves the structured observation, then separately record live rollout and resource numbers; tests and source review are not deployment receipts.
