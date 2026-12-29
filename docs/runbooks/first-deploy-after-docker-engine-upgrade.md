# First deploy after a Docker Engine upgrade

Applies to `cluster-utils deploy stack` from 0.13.0. That version lists the services it will replace before it submits, and refuses to replace a single-replica service with the deploy label `cluster.restart.protected=true` unless it is named with `--allow-restart`.

**The first deploy of each stack after an Engine upgrade can restart a service that the list calls unchanged, a protected one included.** A newer manager stores default values that the running task was stored without. Swarm sees a difference, but its API does not show it, so the command cannot warn.

| Upgrade crosses | Services that can restart |
| --- | --- |
| 25.0.0 | every service with a healthcheck in its stack file |
| 27.0.1 | every service with a `tmpfs` mount that sets options |
| a later version | unknown until somebody checks what it stores |

## Before the upgrade

Write down the current version: `docker version --format '{{.Server.Version}}'` on each manager.

## First deploy of each stack

1. Do not rely on the list or on the protection label for this deploy. Assume that every service in the table restarts.
2. Pick a time when those services may restart. For a stack that a game server depends on, first check that nobody is playing. Treat databases, login and the secret store the same way.
3. Deploy one stack at a time, and wait until its services have converged before the next one.
4. If the stack holds the secret store, check that it is unsealed afterwards.

That deploy stores the new defaults, so the list should be reliable again for that stack afterwards.

## Source

The limit was read in the moby source and has not been tested on a real Swarm. The reasoning is in the cluster-utils decision record `stack_deploy_unchanged_services_adr.md`.
