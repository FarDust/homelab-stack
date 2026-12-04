# Swarm replica probe

The manager-local probe publishes a snapshot through the existing Node Exporter textfile collector. The [ADR](../../docs/adr/swarm_replica_deficit_monitoring_adr.md) describes its counting rules and rollout.

Run the tests with `uv run --frozen --project tools/swarm-replica-probe pytest tools/swarm-replica-probe/tests`.

## Install or upgrade

The designated maintenance owner installs the verified project revision on one Ready Swarm manager in root-owned `/opt/swarm-replica-probe`. Confirm that the existing Node Exporter reads `/var/lib/node_exporter/textfile_collector`.

For an in-place upgrade, stop the two units as root before replacing the project files or its environment. The last published file stays eligible until its timestamp expires while the upgrade proceeds.

```sh
set -eu
systemctl stop swarm-replica-probe.timer
systemctl stop swarm-replica-probe.service
for unit in swarm-replica-probe.timer swarm-replica-probe.service; do
  state=$(systemctl show --property=ActiveState --value "$unit")
  case "$state" in
    inactive|failed) ;;
    *) printf '%s is still %s\n' "$unit" "$state" >&2; exit 1 ;;
  esac
done
```

From the installed project directory, run as root:

```sh
set -eu
test "$(pwd -P)" = /opt/swarm-replica-probe
venv=/opt/swarm-replica-probe/.venv
test ! -L "$venv"
UV_LINK_MODE=copy \
  UV_PYTHON_INSTALL_DIR=/opt/swarm-replica-probe/.python \
  UV_PROJECT_ENVIRONMENT="$venv" \
  uv sync --frozen --reinstall --no-dev --python 3.13 --managed-python
resolved_python=$(readlink -f "$venv/bin/python")
case "$resolved_python" in
  /opt/swarm-replica-probe/.python/*) test -x "$resolved_python" ;;
  *) printf '%s\n' 'The probe interpreter is outside its managed install directory.' >&2; exit 1 ;;
esac
install -m 0644 deploy/swarm-replica-probe.service /etc/systemd/system/swarm-replica-probe.service
install -m 0644 deploy/swarm-replica-probe.timer /etc/systemd/system/swarm-replica-probe.timer
systemctl daemon-reload
systemctl start swarm-replica-probe.service
systemctl show swarm-replica-probe.service -p Result -p ExecMainStatus
```

Copy mode and reinstall replace dependency links into the uv cache. The interpreter check confirms the environment will remain readable when `ProtectHome=yes` hides `/root` and `/home`. If the check fails, archive the verified probe-owned `.venv` and rerun from the same project revision before starting the unit.

Require `Result=success`, `ExecMainStatus=0` and a snapshot timestamp from the new run. Confirm that Prometheus sees exactly one producer with `swarm_replica_snapshot_timestamp_seconds{job="node-exporter"}` younger than three minutes and that its counts match the selected manager's task and node view. Enable the timer with `systemctl enable --now swarm-replica-probe.timer` and confirm the timestamp advances. Seed this scrape before enabling the alert rules on the first rollout.

## Hand off or uninstall

On the outgoing manager, run as root:

```sh
set -eu
systemctl disable --now swarm-replica-probe.timer
systemctl stop swarm-replica-probe.service
for unit in swarm-replica-probe.timer swarm-replica-probe.service; do
  state=$(systemctl show --property=ActiveState --value "$unit")
  case "$state" in
    inactive|failed) ;;
    *) printf '%s is still %s\n' "$unit" "$state" >&2; exit 1 ;;
  esac
done
snapshot=/var/lib/node_exporter/textfile_collector/swarm_replicas.prom
test ! -L "$snapshot"
if test -e "$snapshot"; then
  test -f "$snapshot"
  archive="$snapshot.$(date -u +%Y%m%dT%H%M%S.%NZ).retired"
  mv --no-clobber -- "$snapshot" "$archive"
  test ! -e "$snapshot"
  test -f "$archive"
fi
```

Node Exporter reads only `*.prom`, so the archived capture remains available for diagnosis without contributing a second producer. Confirm that the outgoing instance disappears from the query before seeding the replacement, then verify exactly one fresh producer again.

A failed job leaves the last successful file and its timestamp in place. Prometheus rejects snapshots older than three minutes. For a full rollback, use the uninstall steps and revert the corresponding alert rules.
