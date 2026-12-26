# Refuse image builds on the Swarm manager at the Engine API

Status: accepted, 2026-12-08. Amends the alternatives of [manager_admission_guard_adr.md](manager_admission_guard_adr.md).

## Context

`fardustdev` is the only Swarm manager (2 vCPUs). Builds and tests on it starve the Swarm services and raft (see the guard ADR for the 2026-12-08 incident). The rule is that builds and tests run on `frost-fang`.

The admission guard follows container start events, so it sees containers that tests start, but a build does not start a container: `docker build`, `docker compose build` and `docker buildx build` with the default `docker` driver run inside dockerd through `POST /build`, `POST /session` and `POST /grpc`. A buildx `docker-container` builder is a long-lived `buildx_buildkit_*` container that receives each build through `POST /containers/{name}/exec`. Many scripts in several repositories could still build on the manager this way (deploy helpers, release runbooks, CI fallbacks, mod builders). Patching each one leaves the next one open; the control belongs at the one point every build passes through, the Engine API of the manager.

The production needs of the manager were checked on 2026-12-08: Swarm deploys (`docker stack deploy`, service create and update), image pulls, `docker run --rm` helpers of `cluster-utils` and the node retention jobs, and the guard's own Engine calls. None of them builds. One of them looked like a build: the daily `disk-cleanup` job ran `docker builder prune`, which the CLI aliases to `docker buildx prune` and which reaches the Engine through `/grpc`; it now runs with `DOCKER_BUILDKIT=0`, which keeps the Engine endpoint `/build/prune`. The only build path in production tooling was `cluster-utils deploy build-service` (the trust-agent image, published to the registry by tag); from cluster-utils 0.6.0 it targets the build node by default (that repository's ADR `build_node_default_adr.md`). Roll this plugin out after 0.6.0 is installed on the manager. The manager-only `main-cluster-utils-mcp:latest` image was last built on 2026-04-01; its next build runs on the build node and is pushed to the registry.

## Decision

1. A Docker [authorization plugin](https://docs.docker.com/engine/extend/plugins_authorization/) on the manager refuses image builds. It is the `authz` command of `tools/manager-admission-guard` (Starlette on uvicorn), on a socket that systemd holds at `/run/docker/plugins/manager-build-refusal.sock`. It refuses:
   - `/build`, `/session` and `/grpc` with any API version prefix (classic builder, BuildKit session and controller); `/build/prune` and `/build/cancel` stay allowed;
   - container create named `buildx_buildkit_*` or from a `buildkit` image (any registry, tag or digest);
   - `start` and `exec` on containers named `buildx_buildkit_*`.
   Every other request is allowed; responses are not inspected. The refusal reaches the client as `Error response from daemon: authorization denied by plugin manager-build-refusal: ... Build on frost-fang instead ...`.
2. The Engine loads the plugin through `"authorization-plugins": ["manager-build-refusal"]` in `/etc/docker/daemon.json` and a configuration reload (`systemctl reload docker`, SIGHUP). `authorization-plugins` is one of the options the Engine documents as reloadable without restarting the daemon ([configuration reload behavior](https://docs.docker.com/reference/cli/dockerd/#configuration-reload-behavior)); containers, Swarm tasks and raft are not touched. The guard ADR rejected an authorization plugin because it assumed a restart; that assumption was wrong.
3. The guard refuses containers named `^buildx_buildkit_` (it exempted them before), so a builder that is started by container ID, which the plugin does not resolve, is stopped within seconds.
4. A container create without its body is an explicit error: Engine 29.9 accepts only JSON creates and forwards JSON bodies up to 4 MiB to the plugin, rejecting larger ones itself (moby `docker-v29.9.3`), so no create is decided on missing data.
5. An unreadable authorization request (missing method or URI, body that is not base64, a container create body that is not a JSON object) is answered with `Err`: the Engine denies it and shows the error. It never reads as an allow.
6. systemd socket activation: the socket unit holds the listening socket before `docker.service`, so Engine calls queue while the service restarts instead of failing. The service runs as a dynamic user with no network, no Docker socket and no state; refusals and errors go to the journal as JSON lines without query strings or bodies.

## Alternatives

- [opa-docker-authz](https://github.com/open-policy-agent/opa-docker-authz) (Open Policy Agent project, CNCF graduated; 110 stars on 2026-12-08, OPA itself 12.5k; Apache-2.0): meets the library bar and is the general-purpose choice. Its deny message is fixed (`request rejected by administrative policy`), so a refused build cannot say where to build instead, and a Rego policy plus a managed plugin image is more machinery than three path rules. Rejected for the message; it remains the choice if the policy grows past path and name rules.
- `docker/go-plugins-helpers` (the Engine's own Go SDK) in a new Go binary: the protocol is three JSON endpoints, and the repository's tools are Python or Rust. The Python adapter uses Starlette (12.9k stars on 2026-12-08, BSD-3-Clause) and uvicorn (11.3k stars, BSD-3-Clause), both above the 1,000-star bar.
- Extending the start-event guard only: it cannot see `/build`, `/session` or `/grpc`, which start no container.
- A wrapper around the `docker` CLI or a buildx configuration on the manager: advisory, bypassed by an absolute path, the Engine SDK or `DOCKER_HOST` from another machine.
- BuildKit configuration (`buildkitd.toml`, worker limits): bounds a build instead of refusing it; the manager should run none.

## Consequences

- Every Engine API call on the manager now makes two extra local calls (request and response). Measured after rollout (see Verification). If the plugin service is down the socket still accepts and systemd starts the service; if it cannot start at all, Engine API calls on the manager fail with the plugin error.
- dockerd validates configured authorization plugins on start and on every configuration reload: it refuses to start, and exits on a reload, when the plugin does not answer (moby `docker-v29.9.3`, `daemon/command/daemon.go`). With the plugin broken, a later reload or restart of the only manager's Engine would stop it, and Swarm tasks on the manager with it. The unit's `RestartPreventExitStatus=2` leaves a plugin with a settings or socket error stopped, so such an error must be fixed before any Engine reload or restart. Mitigations: systemd holds the socket and starts the service on demand; the plugin has no state or network to fail on; every upgrade restarts and probes it; every Engine reload or restart is preceded by the `Plugin.Activate` probe; the README has a break-glass procedure (restore `daemon.json`, `reset-failed`, start) for a dockerd that is already down. Rollback while dockerd runs is one reload.
- A legitimate manager build would need the rollback. None exists today; a future need is a new decision in this ADR, not an exemption header (headers are set by any client).
- `cluster-utils deploy build-service` from the manager fails until the manager has SSH access to the build node; run it from a machine that has it, or on the build node.
- The plugin trusts the Engine's request. Anyone with the Docker socket is root and can remove the plugin; like the guard, it stops careless jobs, not hostile ones.

## Rollout and rollback

Install as in the tool README: install the package, `systemctl enable --now manager-build-refusal.socket`, check that the socket answers `Plugin.Activate`, append `manager-build-refusal` to `authorization-plugins` in `/etc/docker/daemon.json` (keep a dated copy), `systemctl reload docker`, confirm dockerd is still active, remove builder containers that were already running (the guard only caps those), and verify.

Rollback: restore the dated `daemon.json` copy, `systemctl reload docker`, then `systemctl disable --now manager-build-refusal.socket manager-build-refusal.service`. The order matters: disable the socket only after the Engine has stopped using the plugin.

## Rollout incident (2026-12-08)

The first rollout (0.3.0) at 16:11:11 UTC denied every Engine API call on the manager: the plugin required the field `RequestURI`, as the protocol documentation names it, while the Engine sends `RequestUri` (Go struct tag in moby `pkg/authorization/api.go`). Each request failed validation and was answered with `Err`, which is the designed fail-closed path. `daemon.json` was restored and reloaded at 16:11:22 UTC; Engine API clients (Traefik, monitoring, sablier) saw about 11 s of denials; Swarm tasks and dockerd kept running. 0.3.1 reads the wire name, and its tests use a request in the Engine's wire format. The unit tests had used the documented names on both sides, so they could not catch it: a rollout now requires the integration test below against a real Engine first.

## Verification

- Off the manager: `uv run --frozen --project tools/manager-admission-guard pytest tools/manager-admission-guard/tests` (policy table for refused and allowed endpoints, protocol adapter, malformed input, CLI socket check).
- Before any rollout, against a disposable Engine of the same major version off the manager (`docker:29-dind` started with `--authorization-plugin=manager-build-refusal` and the plugin socket mounted at `/run/docker/plugins`): `docker info`, pull, `run --rm`, `exec`, `logs -f`, `attach`, `events`, Swarm init with service create and update, and `DOCKER_BUILDKIT=0 docker builder prune` are allowed; `docker build` (BuildKit and classic), `buildx create --bootstrap` and a `moby/buildkit` create are refused with the message; `docker info` latency is compared with the same Engine without the plugin. 2026-12-08, Engine 29.10.1 in WSL: all as expected, 0 plugin errors, median `docker info` 0.35 s with and without the plugin.
- On the manager, the smallest probe: a `docker build` of a one-line Dockerfile from stdin is refused with the message naming `frost-fang`; `docker buildx create --driver docker-container --bootstrap` is refused (without `--bootstrap` buildx only writes a local record and contacts no Engine); `docker pull`, `docker service ls`, a `docker run --rm alpine true` helper, `docker exec` (hijacked), `docker events` (streaming), `DOCKER_BUILDKIT=0 docker builder prune` and a service update still work; Traefik keeps seeing service updates; `docker info` latency before and after.
- Review date: 2027-01-08, with the journal count of refusals and errors.
