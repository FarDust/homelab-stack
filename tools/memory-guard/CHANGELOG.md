# Changelog

## 0.7.1

- The scheduled tasks start through `uvw` instead of `conhost.exe --headless`, so a failed run shows in `LastTaskResult`.
  The `-Uv` parameter of the two registration scripts is now `-Uvw`. See `docs/adr/memory_guard_adr.md` (addendum 2026-12-29).

## 0.7.0

- New condition `codex_fanout`: alerts when the descendants of `codex.exe` exceed 150 or their `node` private bytes
  exceed 8 GB, in two consecutive samples. The alert states the counts and limits and says to archive idle Codex
  threads, because each loaded thread holds its own stdio MCP set (measured 2026-12-16: 642 descendants, 22 GB).
  Settings `MEMORY_GUARD_CODEX_FANOUT_ENABLED` (default true, kill switch), `MEMORY_GUARD_CODEX_PROCESS_NAME`,
  `MEMORY_GUARD_CODEX_MAX_DESCENDANTS`, `MEMORY_GUARD_CODEX_MAX_NODE_GB`. No Codex running is not a breach. A run
  without a verdict (switch off, failed probe, unreadable processes) never announces a recovery, and a failed probe
  never holds back a memory alert. State files without the new row load unchanged. See `docs/adr/memory_guard_adr.md` (addendum 2026-12-16, 0.7.0).

## 0.6.0

- `publish-headroom` also writes `memory_guard_volumes.prom`, with free, size and readable gauges per fixed volume
  (labels `host`, `volume`, `role`) and a sample timestamp. It sits behind `MEMORY_GUARD_VOLUMES_PUBLISH_ENABLED`
  (default false); roles come from `MEMORY_GUARD_VOLUME_ROLES` and `MEMORY_GUARD_VOLUME_DEFAULT_ROLE`. The two
  textfiles fail independently and either failure exits 1.
- New Grafana rule `windows_volume_critical_free_bytes`: free space under 2 GB on any volume whose role is not
  `full-ok`, while the sample is fresh. See `docs/adr/memory_guard_adr.md` (addendum 2026-12-02, 0.6.0).
- Companion rules `windows_volume_sample_stale` (no data alerts) and `windows_volume_unreadable_or_missing`; unlisted
  volumes get role `unassigned`, configured but absent volumes publish `memory_guard_volume_configured_missing`.

## 0.5.1

- Label the pool count as modulo 2³², read wrapped 32-bit allocation counters, and report inconsistent count/byte snapshots as unknown.

## 0.5.0

- The RAM alert is now named `available RAM (free + standby)` (it always measured free plus standby memory).
- New condition `nonpaged_pool`: kernel non-paged pool above `MEMORY_GUARD_MAX_NONPAGED_PCT` (default 20) percent of
  physical RAM alerts as `low kernel non-paged pool`, with its share of physical RAM and the limit.
- Every alert carries `page reads/s` (WMI `PageReadsPersec`, read in process because `Get-Counter` fails with c0000bb8
  on the desktop) and the live `File` pool tag allocations. A reading that cannot be taken prints
  `unknown (<reason>)`; nothing is invented.
- De-duplication: one alert per state change. The pool alert repeats only after `MEMORY_GUARD_NONPAGED_GROWTH_GB`
  (default 1) of growth or as a `MEMORY_GUARD_NONPAGED_REMINDER_H` (default 6) hour reminder; low RAM follows the same
  reminder while the pool is active and unchanged.
- The state file gains an optional `reference` per condition; a 0.4.0 state file loads (the new row starts fresh).
- `check --max-nonpaged-pct` overrides the limit for forced-threshold tests; `sample` and `check` print
  `physical_total`. See `docs/adr/memory_guard_adr.md` (addendum 2026-11-27, 0.5.0).
- A pool that recovers and breaches again alerts at once. An unexpected diagnostics failure prints as `unknown (...)`
  and the alert still goes out. The pool tag buffer retry is bounded. A state file missing a row other than the pool
  row is an explicit error.

## 0.4.0

- New command `memory-guard publish-headroom [--env-file PATH]`: samples Windows free virtual memory (commit limit
  minus commit charge, the value `check` already reads) and writes
  `/var/lib/node_exporter/textfile_collector/memory_guard_commit.prom` inside the already running WSL distro with the
  gauges `memory_guard_commit_headroom_bytes{host="..."}` and `memory_guard_commit_sample_timestamp_seconds{host="..."}`.
  The write is atomic (`cat > .tmp && mv` as root, content on stdin, 30 s timeout); a failure exits 1 with the reason on
  stderr. A stopped distro is never started (exit 0, `distro_not_running`).
- Feature flag `MEMORY_GUARD_HEADROOM_PUBLISH_ENABLED` (default false: exit 0 without touching WSL); new settings
  `MEMORY_GUARD_HEADROOM_HOST_LABEL` (default `gabriel-pc`) and `MEMORY_GUARD_HEADROOM_TIMEOUT_S` (default 30).
- `deploy/register-headroom-task.ps1` registers the `memory-guard-headroom` task every minute. See
  `docs/adr/memory_guard_adr.md` (addendum 2026-11-27, 0.4.0).

## 0.3.0

- Cause attribution in every alert: when headroom is low the guard reads the host GPU dedicated usage (PDH counter
  `\GPU Adapter Memory(*)\Dedicated Usage` through pywin32) and the Ollama loaded-model list (`GET /api/ps` on
  `MEMORY_GUARD_OLLAMA_URL`) and prints `cause: GPU model resident: <model> (<size>), unloads ~<N> min from now`,
  `cause: guest page cache (...)`, `cause: GPU memory held without an Ollama model...` or
  `cause unknown: <reason>`. A missing counter or an unreachable endpoint is reported, never guessed.
- Only low free virtual memory is attributed (a RAM-only breach gets no cause line), and only when an alert is due or
  the drop is eligible. A model resident in RAM (no VRAM) is named as such; the cache case is labeled a candidate.
- The WSL page-cache drop is skipped while a GPU model is resident (it cannot free GPU commit); the alert says so only
  when the drop would otherwise have run. Any probe failure becomes `cause unknown: <reason>` and the alert still goes
  out; probe errors never include the endpoint URL.
- New settings: `MEMORY_GUARD_OLLAMA_URL`, `MEMORY_GUARD_OLLAMA_TIMEOUT_S`, `MEMORY_GUARD_GPU_OTHER_GB`. New
  dependencies: httpx, pywin32 (Windows). See `docs/adr/memory_guard_adr.md` (addendum 2026-11-25, 0.3.0).

## 0.2.0

- Opt-in WSL page-cache drop (default on for the desktop that approved it). When free virtual memory is under the
  threshold in two consecutive samples, the distro is already running, the last attempt is over 10 minutes old and
  fewer than 6 attempts ran in the last hour, a root `sync; drop_caches; compact_memory` runs inside the distro through
  `wsl.exe` with a 60 s timeout. Free virtual, free RAM and `vmmemWSL` private bytes before and after go into the alert
  or recovery message and into `reclaim.jsonl` in the state directory. A failing, timing-out or unverifiable drop exits
  1 with an actionable cause; the drop runs before the alert, so a slow alert path never delays it. A stopped distro is
  never started and no process is touched. Kill switch: `MEMORY_GUARD_RECLAIM_ENABLED=false`. See
  `docs/adr/memory_guard_adr.md` (addendum 2026-11-25).

## 0.1.1

- A failed alert attempt now counts toward the 30-minute rate limit (the run still exits 1), so a path that delivers but fails its receipt cannot repeat the alert every 5 minutes.

## 0.1.0

- First release: `check` and `sample` commands; commit charge, free RAM and non-paged pool read through
  `GetPerformanceInfo` and psutil; alert after two consecutive low samples, one alert per condition per 30 minutes,
  recovery message; read-only (never touches a process); Task Scheduler launcher. See `docs/adr/memory_guard_adr.md`.
