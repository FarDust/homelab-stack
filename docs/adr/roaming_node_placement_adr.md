# Placement on roaming nodes, and automatic availability of pop-os

Status: accepted, 2026-12-24.

## Context

pop-os is a person's laptop. Gabriel asked on 2026-12-24 that it become an ephemeral node of the cluster while it is on mains power and for 30 minutes after that power is removed. It joins once and stays a member; only its availability changes. Its labels are `site.name=roaming`, `node.ephemeral=true` and `load.tier=light`.

An audit of every service whose constraints accept such a node (2026-12-24, `docker service inspect`) found some that must not run there:

| Service | Why it must not run on the laptop | Constraint added |
| --- | --- | --- |
| `disk-cleanup` | `docker system prune` and `docker builder prune -af` delete containers and build cache that belong to the person, not to the cluster | `node.labels.site.name != roaming` |
| `crowdsec` | reads the whole of `/var/log` of a personal machine | same |
| `authelia-users` | copies a secret into a local volume of the node; Authelia itself is at 0 replicas | same |
| `cadvisor` | the most expensive global service: 0.14 cores and 238 MiB on average on the busiest node over 24 h; the laptop already runs Netdata | same |
| `mcp-playwright` | one replica with a node-local browser cache (962 MB on the manager in the 2026-10-13 audit), on a slow disk | same |
| `factorio` | one replica whose world is a node-local volume; on another node it starts from whatever volume is there | `node.labels.node.ephemeral != true` |

These global services stay, because they make the node observable: `node-exporter`, `vector`, `docker-health-telegraf`, the Portainer agent, `mtu-probe` and `mtu-blackbox`. Each averaged at most 0.01 cores and 64 MiB on the busiest node over the same 24 h. `inotify-sysctl-reconciler` (2 MiB) also stays; the value it sets is already in place there. `rclone-metrics-proxy` (14 MiB) has no definition in this repository and is unchanged.

## Decision

1. Add the constraints above. `site.name` and `node.ephemeral` are existing labels with these meanings; no label is introduced.
2. `factorio` in `stacks/hobby/gaming.yml` described a global service on the manager, while the live service has one replica on a worker and uses the `traefik-public` network. The file now matches the live service, plus the new constraint.
3. A manager-side helper sets the availability of pop-os, and only of that node, from its power state: `active`, `pause` or `drain`. This is an exception, for that node, to the rule in `AGENTS.md` that agents never drain a node. The helper refuses every other node and never removes a node from the Swarm.

## Alternatives

- Change nothing and keep the node drained: it would never do useful work.
- Leave and rejoin the Swarm on each power change: rejected by Gabriel; membership changes are the costly part.
- A new label such as `laptop`: `site.name=roaming` already says it.
- Forbid every service without a reservation: it would exclude the light stateless services the node is for.

## Consequences

- A second roaming node is excluded from the same services without another change.
- Container metrics from cAdvisor are missing for pop-os. Host metrics and container health remain.
- Images and stopped containers on pop-os are not pruned by the cluster. Its disk needs its owner's attention.
- Stateless services without reservations may still land there and are moved when it drains.

## Verification

`tests/test_roaming_node_placement.py` holds the constraints. After deployment: `docker service ls` shows the global services at their expected count, and the task history of the other nodes shows no lost `disk-cleanup`. For `factorio`, the save file has the same checksum before and after.
