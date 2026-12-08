# Changelog

## 0.3.1

- Fix: read the Engine's wire field `RequestUri` (Go struct tag in moby `pkg/authorization/api.go`); 0.3.0 required the documented `RequestURI`, so every Engine API call on the manager was denied for about 11 s on 2026-12-08 until `daemon.json` was rolled back. Tests now use the Engine's wire format.

## 0.3.0

- `authz` command: a Docker authorization plugin on a systemd socket that refuses image builds on the manager (`/build`, `/session`, `/grpc`, buildx builder containers by name or `buildkit` image) with a message naming the build node; unreadable requests are explicit errors. Units `deploy/manager-build-refusal.{socket,service}`; the README appends it to `authorization-plugins` in `daemon.json`.
- The guard refuses buildx builder containers (`^buildx_buildkit_`) instead of exempting them.

## 0.2.0

- Independent review fixes: requests timeouts and connection errors become explicit Engine errors; start-up reconcile caps ad-hoc containers already running and events replay from the start time; the job's own CPU shares and quota are never loosened; Engine warnings or limits that do not read back fail the admit; label-exempt containers leave the budget count; an Engine error (409, or 500 "marked for removal") on a container that already stopped counts as gone; list rows without Id or Names fail; regex and quota settings are validated; the unit sets `MemorySwapMax=0`, `RestartPreventExitStatus=2` and more sandboxing; CI runs the tests and ruff. Second review: a quota without a period uses the 100 ms default, `State.Running` is required, a cut event stream is an Engine error, ledger failures are their own error, reconcile rows carry `source: reconcile`, and blocked syscalls return EPERM.

## 0.1.1

- Refuse on swap only under 256 MiB free (was 1 GiB): the manager keeps cold pages in swap for days, which refused every helper container; active thrash is caught by memory PSI.
- The long-lived buildx builder (`^buildx_buildkit_`) is exempt and no longer spends the ad-hoc budget.
- Fix: read the container id from `Actor.ID`; Engine API 1.52 events have no top-level `id`, and 0.1.0 exited on the first start event.

## 0.1.0

- Follow container start events on the Swarm manager: refuse test-job names and starts over budget or under pressure, cap the rest (CPU shares 128, 1 CPU, 1 GiB, no swap), record every decision.
