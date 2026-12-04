# Swarm replica probe

The manager-local probe publishes a snapshot through the existing Node Exporter textfile collector. The [ADR](../../docs/adr/swarm_replica_deficit_monitoring_adr.md) describes its counting rules and rollout.

Run the tests with `uv run --frozen --project tools/swarm-replica-probe pytest tools/swarm-replica-probe/tests`.

The designated maintenance owner installs the project on one Ready Swarm manager in root-owned `/opt/swarm-replica-probe`. From that directory, run `UV_PYTHON_INSTALL_DIR=/opt/swarm-replica-probe/.python uv sync --frozen --no-dev --python 3.13 --managed-python`. This keeps Python under `/opt` where the sandboxed unit can read it. Install the unit and timer from `deploy/`. Confirm the local unit can publish and the existing Node Exporter can read files in `/var/lib/node_exporter/textfile_collector` before enabling the timer.

A failed job keeps the last successful `swarm_replicas.prom` and its timestamp. Prometheus rejects samples after three minutes. Roll back by disabling the timer and reverting the corresponding alert rules.
