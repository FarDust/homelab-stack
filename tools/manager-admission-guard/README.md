# Manager admission guard

Runs on the Swarm manager. For every container that starts without a Swarm task label (an ad-hoc `docker run`):

- refuses (stops) it when its name matches a test-job pattern, when more than `max_adhoc` ad-hoc containers run, or when memory PSI, swap headroom or CPU PSI are past their thresholds;
- otherwise caps it at CPU shares 128, 1 CPU and 1 GiB with no swap, never loosening a limit the job set itself;
- refuses buildx builder containers (`^buildx_buildkit_`): builds run on frost-fang;
- leaves alone Swarm tasks and containers labelled `io.tralmor.manager-admission=exempt`;
- writes each decision to `/var/lib/manager-admission-guard/decisions.jsonl` and the journal.

The [ADR](../../docs/adr/manager_admission_guard_adr.md) gives the reasons and thresholds. Settings use the `MANAGER_ADMISSION_GUARD_` prefix (see `cli.py`).

The `authz` command is a Docker authorization plugin that refuses image builds on the manager (`/build`, `/session`, `/grpc` and buildx builder containers) with a message that points to the build node. It runs on the systemd socket `/run/docker/plugins/manager-build-refusal.sock`; settings use the `MANAGER_BUILD_REFUSAL_` prefix (`manager`, `build_node`). Decision: [manager_build_refusal_adr.md](../../docs/adr/manager_build_refusal_adr.md).

Run the tests off the manager: `uv run --frozen --project tools/manager-admission-guard pytest tools/manager-admission-guard/tests`.

## Install or upgrade (root, on the manager)

```sh
set -eu
install -d -m 0755 /opt/manager-admission-guard
cp -r pyproject.toml uv.lock .python-version src deploy /opt/manager-admission-guard/   # deploy/ holds the systemd units
cd /opt/manager-admission-guard
UV_LINK_MODE=copy UV_PYTHON_INSTALL_DIR=/opt/manager-admission-guard/.python \
  UV_PROJECT_ENVIRONMENT=/opt/manager-admission-guard/.venv \
  uv sync --frozen --reinstall --no-dev --compile-bytecode --python 3.13 --managed-python
install -m 0644 deploy/manager-admission-guard.service /etc/systemd/system/manager-admission-guard.service
install -m 0644 deploy/manager-build-refusal.socket deploy/manager-build-refusal.service /etc/systemd/system/
install -d -m 0755 /etc/systemd/system/user.slice.d
install -m 0644 deploy/user-slice-weight.conf /etc/systemd/system/user.slice.d/50-manager-cpu-weight.conf
systemctl daemon-reload
systemctl enable --now manager-admission-guard.service
systemctl restart manager-admission-guard.service   # pick up a new version
# The Engine cannot start or reload while the plugin does not answer: restart it and probe it after every upgrade.
if systemctl is-enabled -q manager-build-refusal.socket; then
  systemctl restart manager-build-refusal.service
  curl -sf --unix-socket /run/docker/plugins/manager-build-refusal.sock -X POST http://plugin/Plugin.Activate
fi
cat /sys/fs/cgroup/user.slice/cpu.weight   # expect 20
```

Enable the build refusal plugin (once; a configuration reload, not a daemon restart):

```sh
set -eu
systemctl enable --now manager-build-refusal.socket
# The plugin must answer before the Engine uses it.
curl -sf --unix-socket /run/docker/plugins/manager-build-refusal.sock -X POST http://plugin/Plugin.Activate   # {"Implements":["authz"]}
cp -p /etc/docker/daemon.json /etc/docker/daemon.json.pre-build-refusal-$(date -u +%Y%m%dT%H%M%SZ)
# Append to any existing authorization-plugins list instead of replacing it.
jq '."authorization-plugins" = ((."authorization-plugins" // []) | if index(["manager-build-refusal"]) then . else . + ["manager-build-refusal"] end)' \
  /etc/docker/daemon.json > /etc/docker/daemon.json.new
mv /etc/docker/daemon.json.new /etc/docker/daemon.json
systemctl reload docker
journalctl -u docker --since -1min | grep -i -E 'reload|authz|authorization'
systemctl is-active docker   # the Engine exits on a reload whose plugin does not answer
# Builders that were running before the plugin are only capped by the guard: remove them.
docker ps -a --filter name=^buildx_buildkit_ --format '{{.Names}}' | xargs -r docker rm -f
```

Verify, as an unprivileged user:

```sh
printf 'FROM scratch\n' | docker build -                     # refused: "authorization denied by plugin manager-build-refusal ... frost-fang"
docker buildx create --name refusal-probe --driver docker-container --bootstrap   # refused
docker buildx rm refusal-probe 2>/dev/null || true             # drop the local builder record
docker info >/dev/null && docker service ls >/dev/null && docker pull -q alpine:3.22
timeout 10 docker events --since 10m --until 1s | head -1     # streaming responses still pass
docker run --rm alpine:3.22 true                              # helper containers still run
docker exec "$(docker ps -q | head -1)" true                  # hijacked exec still works
DOCKER_BUILDKIT=0 docker builder prune -f --filter until=100000h   # Engine cache prune stays allowed
```

Verify with a throwaway container: `docker run --rm --name pgtest-guard-check alpine sleep 60` must stop within seconds and leave a `refuse` row; `docker run -d --name guard-cap-check alpine sleep 60` must show `HostConfig.Memory=1073741824` and an `admit` row.

## Rollback

Build refusal first, in this order (the Engine must stop using the plugin before its socket goes):

Before every Engine reload or restart on the manager, probe the plugin (`curl ... Plugin.Activate` above): dockerd exits on a reload, and refuses to start, while a configured authorization plugin does not answer.

Break-glass when dockerd is down because the plugin cannot start:

```sh
cp -p /etc/docker/daemon.json.pre-build-refusal-<stamp> /etc/docker/daemon.json   # or remove "manager-build-refusal" from authorization-plugins
systemctl reset-failed docker.service
systemctl start docker.service
```

Normal rollback:

```sh
cp -p /etc/docker/daemon.json.pre-build-refusal-<stamp> /etc/docker/daemon.json
systemctl reload docker
systemctl disable --now manager-build-refusal.socket manager-build-refusal.service
```

Guard:

```sh
systemctl disable --now manager-admission-guard.service
rm /etc/systemd/system/user.slice.d/50-manager-cpu-weight.conf
systemctl daemon-reload
systemctl set-property --runtime user.slice CPUWeight=100 IOWeight=100
```

Caps already applied stay on their containers until they exit.
