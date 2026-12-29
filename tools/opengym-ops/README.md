# opengym-ops

Commands for the openGym stack, run on the Swarm manager: `bootstrap-bucket`, `init`, `status`, `move --to TIER [--source-is-off NODE]`.
The order and the checks are in the [runbook](../../docs/runbooks/opengym.md); the reasons are in the [ADR](../../docs/adr/opengym_stack_adr.md).

The tool reads images, secrets and settings from the rendered stack file, so they exist only there. It runs each step as a one-off Swarm
job with a memory limit, on the node that owns the data. `OPENGYM_OPS_*` variables point it at another stack for a drill.

Test: `uv run pytest`, `uv run ruff check .`, `uv run ruff format --check .`.

Drill: `uv run drill/run.py <keeper image>` on a node with Docker, about 2 GB of memory. It starts two privileged Docker-in-Docker
containers as Swarm nodes, moves invented data there and back, loses a node, and removes what it created.
