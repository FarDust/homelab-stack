# node-retention

Standing disk retention policy for a CI/build worker node. Decision record:
[docs/adr/node_disk_retention_adr.md](../../docs/adr/node_disk_retention_adr.md).

```bash
uv run --project tools/node-retention node-retention plan          # dry run, Rich table on stderr
uv run --project tools/node-retention node-retention plan --json   # manifest-shaped plan on stdout
uv run --project tools/node-retention node-retention apply         # manifest first, then delete
uv run --project tools/node-retention node-retention guard         # metrics; tmpfs collection; applies only under the floor
uv run --project tools/node-retention node-retention shm-gc --dry-run  # idle /dev/shm job trees (drop --dry-run to remove)
uv run --project tools/node-retention node-retention verify-images # exit 1 when a protected image is missing or drifted
uv run --project tools/node-retention node-retention remove-entries --root DIR --names-file FILE --reason WHY --dry-run  # exactly the named entries
```

`remove-entries` reads every process, so on a node run it with the capabilities of the apply unit:

```bash
sudo systemd-run --wait --pipe --collect -p User=atelo -p EnvironmentFile=/home/atelo/.config/node-retention.env \
  -p "AmbientCapabilities=CAP_SYS_PTRACE CAP_DAC_READ_SEARCH" -p "CapabilityBoundingSet=CAP_SYS_PTRACE CAP_DAC_READ_SEARCH" \
  -p NoNewPrivileges=yes /home/atelo/node-retention/.venv/bin/node-retention remove-entries --root DIR --names-file FILE --reason WHY --dry-run
```

It does not look for symlinks or units that point at a named directory: check those first.

Configuration comes from `NODE_RETENTION_*` variables (see `deploy/node-retention.env.example`). Two system
timers run it (with the read capabilities the process scan needs): `node-retention-guard@<user>` every 10 minutes and `node-retention-apply@<user>` every 6 hours. The system timer
`node-retention-shm-gc@<user>` runs `shm-gc` on its own, 10 minutes after its previous run ends, from `~<user>/node-retention-shm`, so a hold
on the user timers does not stop tmpfs collection:

```bash
# release in its own directory, built with copies, then the system units
UV_LINK_MODE=copy uv sync --frozen --python 3.13 --project "$HOME/node-retention-shm"
sudo install -m 644 "$HOME"/node-retention-shm/deploy/node-retention-shm-gc@.{service,timer} /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now "node-retention-shm-gc@$USER.timer"
```

Rollback: `sudo systemctl disable --now "node-retention-shm-gc@$USER.timer"`, then
`sudo systemctl stop "node-retention-shm-gc@$USER.service"` (disabling a timer leaves a running collection), then
remove both unit files and run `sudo systemctl daemon-reload`.

## Deploy and upgrade

For 0.15.1 and newer, first verify the JRA reader that uses logical ledger windows and refuses incomplete scans.
Upgrade and verify both deployed Retention copies. Keep that reader active if either writer rolls back, since old
framed records remain in the ledger. See [framing rollout](../../docs/adr/node_disk_retention_adr.md#framing-retention-writes-0151-2026-12-20).

After installing each reviewed release at the project's deployed directory, rebuild its
environment with copies, including on upgrades. A plain sync may retain existing symlinks:

```bash
UV_LINK_MODE=copy uv sync --frozen --reinstall --python 3.13 --project "$HOME/node-retention"
```

Run `"$HOME/node-retention/.venv/bin/python" -c 'import rich.console, psutil'` and
check both user units after deploying their updated definitions. A failed import or
unit is an explicit deployment failure. Preserve the previous release for rollback;
reinstall that release with the same command before starting its units.

Protected images: `NODE_RETENTION_PROTECTED_IMAGE_REFS` is a JSON object of image reference to expected image id
(empty by default; the node's private settings file supplies the real value, nothing node-specific is committed).
Every image prune is refused, and the command exits 1, when a reference is missing or resolves to another id. Any
other script that prunes images on the node must call `verify-images` first and must never pass `-a` or `--all`.

Layout: `domain` (types, ports, rules; no I/O), `application` (planner, applier, metrics), `adapters` (local
filesystem, `/proc`, Docker CLI, JSONL ledger, textfile publisher), `cli` (composition root).

`apply` also removes `build` and `.dart_tool` of idle Dart/Flutter projects in job dirs without Git, keeping APK/AAB
(`NODE_RETENTION_BUILD_OUTPUT_{ENABLED,IDLE_HOURS,MIN_MIB,DEPTH}`; ADR "Build output in non-git job dirs").

Run the tests with `uv run --project tools/node-retention pytest`.

## Read-only job reporting

Version 0.4.0 adds a separate `node-retention-report` console command. It reports
stale owner trees and containers through the configured existing ledger publisher;
it never invokes the deletion policy. Required `NODE_RETENTION_REPORT_*` fields
provide job identity, original admission epoch/duration, ledger/jobs paths and
publisher executable. The report worker receives at most four seconds, plus a
one-second native termination grace, inside the original job's remaining budget. Partial and unknown coverage return exit 2 with a typed
JSON outcome; cancellation returns the signal-derived nonzero exit.

See the [reporting decision](../../docs/adr/ci_job_report_budget_adr.md) and
[canonical profile/adoption guide](../../host-config/ci-job-reporting/README.md).
Deployment bindings remain private; the committed profile is synthetic. Existing
retention timers and rsyslog activation are unaffected.

The host rsyslog schedule candidate is source at `host-config/logrotate/rsyslog.conf`,
governed by the [activation and rollback decision](../../docs/adr/rsyslog_retention_schedule_adr.md).
It is not installed by this CLI. Native regression checks require Linux's installed
`logrotate` and use synthetic logs in debug mode only:

```bash
uv run --python 3.13 --project tools/node-retention pytest -q tools/node-retention/tests/test_logrotate_policy.py
```
