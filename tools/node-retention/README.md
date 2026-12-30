# node-retention

Standing disk retention policy for a CI/build worker node. Decision record:
[docs/adr/node_disk_retention_adr.md](../../docs/adr/node_disk_retention_adr.md).

```bash
uv run --project tools/node-retention node-retention plan          # dry run, Rich table on stderr
uv run --project tools/node-retention node-retention plan --json   # manifest-shaped plan on stdout
uv run --project tools/node-retention node-retention apply         # manifest first, then delete
uv run --project tools/node-retention node-retention guard         # metrics; tmpfs collection; applies only under the floor
uv run --project tools/node-retention node-retention guard --no-collect-shm # root guard with independent tmpfs collector
uv run --project tools/node-retention node-retention shm-gc --dry-run  # idle /dev/shm job trees (drop --dry-run to remove)
uv run --project tools/node-retention node-retention kept          # old copies that only the owner's list keeps, as JSON
uv run --project tools/node-retention node-retention verify-images # exit 1 when a protected image is missing or drifted
```

Data that stays whatever the rules say is listed in one file for all cleaners, which must be on the node before the tool runs
([decision](../../docs/adr/protected_data_list_adr.md)):

```bash
sudo install -D -m 644 tools/shared/protected_data.json /etc/homelab/protected-data.json
```

To upgrade a node, keep the timers enabled and follow the [rollout order](../../docs/adr/protected_data_list_adr.md#rollout): list first, a plan from the new folder, then an
atomic link change between runs.

Configuration comes from `NODE_RETENTION_*` variables (see `deploy/node-retention.env.example`). Two system
timers run it (with the read capabilities the process scan needs): `node-retention-guard@<user>` every 10 minutes and `node-retention-apply@<user>` every 6 hours. The system timer
`node-retention-shm-gc@<user>` runs `shm-gc` on its own, 10 minutes after its previous run ends, from `~<user>/node-retention-shm`, so a hold
on the user timers does not stop tmpfs collection:

From 0.19.0 the supplied guard unit passes `--no-collect-shm`: the dedicated timer
owns the ten-minute tmpfs collection. Manual `guard` defaults to `--collect-shm`
for compatibility. The six-hour full `apply` still performs its broader policy;
this change removes only the duplicate ten-minute guard path.

```bash
# release in its own directory, built with copies, then the system units
UV_LINK_MODE=copy uv sync --frozen --python 3.13 --project "$HOME/node-retention-shm"
sudo install -m 644 "$HOME"/node-retention-shm/deploy/node-retention-shm-gc@.{service,timer} /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now "node-retention-shm-gc@$USER.timer"
```

Before removing the dedicated collector, restore the guard's `--collect-shm`
mode and verify a successful guard collection. Then rollback:
`sudo systemctl disable --now "node-retention-shm-gc@$USER.timer"`, then
`sudo systemctl stop "node-retention-shm-gc@$USER.service"` (disabling a timer leaves a running collection), then
remove both unit files and run `sudo systemctl daemon-reload`.

## Deploy and upgrade

For 0.19.0, verify the dedicated system timer is enabled and active, its executable
and environment resolve, and its latest completed service run exited successfully
before installing the new guard unit. If this cannot be established, keep the
existing guard unit (its default still collects tmpfs). Install the reviewed runtime
first, then the matching guard unit and daemon-reload while the guard is inactive.
Keep the dedicated timer, its interval and policy settings unchanged. Verify the next
natural guard and dedicated-collector runs separately: only the latter should
collect tmpfs. Retain the previous guard definition/runtime as rollback.

Record before/after CPU time, memory.stat slab_reclaimable, swap deltas and PSI
over comparable natural timer windows. Reduced invocations alone establish the
scheduling repair, not recovery of host memory or admission of a build.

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
other script that prunes images on the node must call `verify-images` first, or read
`node_retention_protected_images_ok` from the textfile directory, and must never pass `-a` or `--all`.

Layout: `domain` (types, ports, rules; no I/O), `application` (planner, applier, metrics), `adapters` (local
filesystem, `/proc`, Docker CLI, JSONL ledger, textfile publisher), `cli` (composition root).

`apply` also removes `build` and `.dart_tool` of idle Dart/Flutter projects in job dirs without Git, keeping APK/AAB
(`NODE_RETENTION_BUILD_OUTPUT_{ENABLED,IDLE_HOURS,MIN_MIB,DEPTH}`; ADR "Build output in non-git job dirs").

Run the tests with `uv run --project tools/node-retention pytest`.

Unused tagged images: `apply` removes an image that no container, service spec or unfinished job uses, once it is older
than `NODE_RETENTION_IMAGE_UNUSED_DAYS` (14), or `NODE_RETENTION_IMAGE_UNUSED_PRESSURE_DAYS` (3) while Docker's filesystem
is at least `NODE_RETENTION_DOCKER_PRESSURE_PERCENT` (85) full. It needs `NODE_RETENTION_SERVICE_IMAGES_FILE`. Tags that
match `image_names` of the owner's list, images without a registry digest and unknown cases stay; `plan` lists each reason.
`NODE_RETENTION_IMAGE_UNUSED_ENABLED=false` turns the rule off. The manifest holds every tag and digest, so
`docker pull <repository>@<digest>` brings a removed image back.

## Read-only handle inspection

`inspect-handles` is separate from retention configuration and deletion. From a
trusted host execution context, obtain the expected host PID namespace and pass
that identity to the inspector; reading an identity inside an arbitrary container
does not establish that it is the intended host namespace.

```bash
uv run --project tools/node-retention node-retention inspect-handles /absolute/owned/tree \
  --expected-pid-namespace 'pid:[123]'
```

The example namespace is a placeholder, not a platform constant. Configuration
uses `NODE_RETENTION_INSPECTION_EXPECTED_PID_NAMESPACE`, `BUDGET_SECONDS` (default
30, maximum 300), `MAX_ENTRIES` and `MAX_THREADS` (default 100,000 each, maximum
1,000,000 each), all under the `NODE_RETENTION_INSPECTION_` prefix.

JSON stdout contains status, reason and namespace evidence. Exit 0 means `clear`
**within the stated procfs-visible-processes-and-per-root-mountinfo scope**; exit
1 means `in_use`; exit 2 means `unknown` or invalid invocation. `complete` describes
coverage, not absence: complete coverage can contain positive references.
Missing trusted scope, permissions, changed identities/censuses/tables, observed
uncovered mount-namespace pins and observation limits prevent a scoped negative.
A positive found before another source fails remains positive.

The command matches inode/device identities, including hardlink FD names and
file-backed mappings, and observes each visible process-root mount view. It
does not enter namespaces, grant capabilities, alter mounts or invoke retention.
It is not an atomic proof of deletability or a census of arbitrary kernel-held
objects, in-flight transfers or future references. See the
[scope and implementation decision](../../docs/adr/node_namespace_handle_inspection_adr.md).

Native tests exercise real procfs, descriptors, cwd, mappings and nsfs metadata.
The two disposable mount-namespace fixtures use util-linux's unprivileged
user/mount namespaces; a host policy denial is reported as a skip, not a pass.
Their injected reduced PID census is fixture-only, not host-wide negative evidence.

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
