# Manager admission guard and login-slice CPU weight

Status: accepted, 2026-12-08.

## Context

`fardustdev` is the only Swarm manager: 2 vCPUs, 16 GiB RAM, 8 GiB swap, about 70 Swarm containers. Its CPU pressure (PSI `some`) sat at 55-60 % for the 30 hours before the incident, so `HostCpuPressureSustained` (above 30 %) fires there all day and no longer draws attention. Swap was already 84 % used (1.3 GiB free).

On 2026-12-08 at 12:42 UTC, agent jobs started on the manager by SSH sessions: test runs (`pytest`, `uv`, `npm`), throwaway Postgres and web containers (`pgtest-*`, `peerhub-dense-bench-*`, `valen-pr481-pg`, `di-web*`, randomly named `node:22-slim` containers), `cluster-utils` runs and a buildx build. Measured on the node and in Prometheus:

| Signal | 12:20-12:40 | 12:42-13:05 |
| --- | --- | --- |
| CPU PSI some (2 min rate) | 0.45-0.78 | 0.97-1.00 |
| Memory PSI some (5 min) | 0.5 % | 24-64 % |
| Swap out | 5 pages/s | 626-696 pages/s |
| Swap free | 1.3-1.5 GiB | 0-0.4 GiB |
| Forks | 50/s | 75-143/s |

The causal chain: the agent jobs took the remaining CPU and pushed the host into swap; the `python -c urllib` healthchecks (3 s timeout) of `japan-trip-backend`, `japan-trip-assistant`, `japan-trip-mcp`, `decision-inbox` and `rabbitmq` timed out; Swarm killed them (`task: non-zero exit (137): dockerexec: unhealthy container`, first at 12:41:19) and restarted them every 2-4 minutes; each restart (image start, interpreter import, OIDC and flag client registration) added load, so the loop sustained itself; `cadvisor` was OOM-killed at its 512 MiB limit at 12:58; raft reads timed out (`GET /tasks` and `GET /configs` DeadlineExceeded, so `docker config ls`, `ephemeral-rebalance` and `swarm-replica-probe` failed). Proof level: the timing and the kill reasons are proven from the Engine journal and task history; that the healthcheck timeouts came from CPU starvation rather than from the services themselves is likely (the same images were healthy for days before 12:41 and nothing was redeployed).

Two gaps let it happen. Login sessions share the CPU with Swarm on equal terms: `user.slice` and `system.slice` both had weight 100, so a handful of SSH sessions could take half the manager. And nothing stopped an ad-hoc `docker run` on the manager: lanes had been told to test on `frost-fang`, but an instruction is not a control.

## Decision

1. `user.slice` gets `CPUWeight=20` and `IOWeight=20` through a systemd drop-in (`tools/manager-admission-guard/deploy/user-slice-weight.conf`). Under contention Swarm services and dockerd get five shares for every one of all login sessions together; when the host is idle, sessions still get all of it. Applied at runtime on 2026-12-08 13:06 UTC with `systemctl set-property --runtime`, then persisted by the drop-in.
2. `tools/manager-admission-guard` (uv package, docker SDK, systemd service) follows container start events. For a container without `com.docker.swarm.task.id`:
   - refuse (stop within 10 s) when the name matches a test-job pattern (`^pgtest-`, `^di-ci-`, `-bench-`, `-pr<N>-pg$`, `^di-web`): tests run on `frost-fang` through `lane-run.sh`;
   - refuse when more than 2 ad-hoc containers run, memory PSI some avg60 is 10 % or more, swap free is under 256 MiB (only near exhaustion: cold swapped pages stay out for days, and active thrash shows in memory PSI), or CPU PSI some avg60 is 85 % or more;
   - otherwise cap it at CPU shares 128 (Swarm tasks have 1024), 1 CPU and 1 GiB with no swap, never loosening a limit the job set itself, so an oversized job fails itself instead of swapping the manager;
   - leave alone containers labelled `io.tralmor.manager-admission=exempt` (for a canonical operation that needs more), and Swarm tasks; buildx builders (`^buildx_buildkit_`) were exempt until 0.3.0 and are refused since, see [manager_build_refusal_adr.md](manager_build_refusal_adr.md);
   - at start-up and after every restart, cap the ad-hoc containers already running (they are not stopped: the guard did not see them start) and follow events from the start time, so a restart gap leaves nothing uncapped;
   - count against the budget only ad-hoc containers that are not exempt by label or name; in a burst the count is taken when each start event is handled, so the earliest container of a burst can be the one refused;
   - verify each cap: Engine warnings or limits that do not read back are a failure, not an admit;
   - record each decision with the host signals in `/var/lib/manager-admission-guard/decisions.jsonl` and the journal. A failed stop or update is recorded with its error and reported; it never reads as success.
3. Alert `ManagerCpuPressureSaturated`: CPU PSI some above 90 % for 5 minutes on `fardustdev`, `critical`. It reuses `node:cpu_psi_some_pct:rate1m` from the `build-node-cpu-pressure` group.

The cap-and-admit path keeps canonical tools working: `cluster-utils` and `node-retention` start short `docker run --rm` helpers on the manager, which fit in 1 CPU and 1 GiB.

- The guard trusts the Swarm task label: a container started with a forged `com.docker.swarm.task.id` label is not checked. The guard stops careless jobs, not hostile ones; the docker socket already grants root to anyone who can use it.
- The ledger has no rotation yet; at a few rows per job it grows slowly. Rotate it with the node's logrotate when it passes 10 MB.

## Alternatives

- Docker authorization plugin to refuse at create time: rejected here on the assumption that it needs a daemon restart. That assumption was wrong (`authorization-plugins` reloads with SIGHUP); superseded for builds by [manager_build_refusal_adr.md](manager_build_refusal_adr.md). Containers stay with the start-event guard, which also applies the pressure budget and caps.
- `cgroup-parent` for all ad-hoc containers: also a daemon setting.
- A wrapper around the `docker` CLI for the login account: advisory, bypassed by any SDK or absolute path.
- Raising healthcheck timeouts: hides the starvation and lengthens real outages.
- More vCPUs for the manager: spends money; a separate decision for Gabriel if the baseline (55 % PSI with no agent load) stays after this change.

## Consequences

- An agent that starts a test container on the manager sees it stop (exit 143, or 137 when the process ignores SIGTERM for the 10 s stop timeout) and finds the reason in the ledger. Agent processes run directly in SSH sessions (pytest, npm) are not stopped; they get the lower weight.
- The 2-ad-hoc budget and thresholds are a stated measure for a 2-vCPU host. Review them when the manager's size changes or by 2027-01-08, with the ledger's refuse and admit counts.
- The baseline pressure remains: about 70 services on 2 vCPUs, 50 forks/s at idle (healthcheck execs). That is its own investigation.

## Verification

- Unit tests: `uv run --project tools/manager-admission-guard pytest` (policy, missing procfs fields, malformed Engine output, failed actions).
- Alert: `promtool test rules tests/prometheus/manager-cpu-saturation-alerts.test.yml`.
- Live: a `pgtest-guard-check` container is refused, a plain container is capped, and both appear in the ledger; `cat /sys/fs/cgroup/user.slice/cpu.weight` reads 20; CPU and memory PSI, swap-out and service restarts are compared before and after over a stated window in the vault note `Learnings/fardustdev manager saturation by agent jobs 2026-12-08`.
