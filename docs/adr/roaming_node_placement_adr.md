# Placement on roaming nodes

Status: accepted, 2026-12-24.

## Context

The cluster gets one roaming node: a machine that is also used for other work and is not always available. It joins once and stays a member; only its availability changes. Its labels are `site.name=roaming`, `node.ephemeral=true` and `load.tier=light`.

An audit of every service whose constraints accept such a node (2026-12-24, `docker service inspect`) found some that must not run there:

| Service | Why it must not run on a roaming node | Constraint added |
| --- | --- | --- |
| `disk-cleanup` | `docker system prune` and `docker builder prune -af` delete containers and build cache that do not belong to the cluster | `node.labels.site.name != roaming` |
| `crowdsec` | reads the whole of `/var/log` of a machine that is also used for other work | same |
| `authelia-users` | copies a secret into a local volume of the node; Authelia itself is at 0 replicas | same |
| `cadvisor` | the most expensive global service: 0.14 cores and 238 MiB on average on the busiest node over 24 h; the node already runs Netdata | same |
| `mcp-playwright` | one replica with a node-local browser cache (962 MB on the manager in the 2026-10-13 audit), on a slow disk | same |
| `factorio` | one replica whose world is a node-local volume; on another node it starts from whatever volume is there | `node.labels.node.ephemeral != true` |

These global services stay, because they make the node observable: `node-exporter`, `vector`, `docker-health-telegraf`, the Portainer agent, `mtu-probe` and `mtu-blackbox`. Each averaged at most 0.01 cores and 64 MiB on the busiest node over the same 24 h. `inotify-sysctl-reconciler` (2 MiB) also stays; the value it sets is already in place there. `rclone-metrics-proxy` (14 MiB) has no definition in this repository and is unchanged.

## Decision

1. Add the constraints above. `site.name` and `node.ephemeral` are existing labels with these meanings; no label is introduced.
2. `factorio` in `stacks/hobby/gaming.yml` described a global service on the manager, while the live service has one replica on a worker and uses the `traefik-public` network. The file now matches the live service, plus the new constraint.
3. `factorio` keeps the image digest that runs today, and carries the labels that [node_local_state_pinning_adr.md](node_local_state_pinning_adr.md) requires for node-local state, so the scheduler cannot start an empty world on another worker.
4. How the node's availability changes is decided with the tool that changes it, in its own pull request.

## Alternatives

- Change nothing and keep the node drained: it would never do useful work.
- Leave and rejoin the Swarm on each power change: rejected by the owner; membership changes are the costly part.
- A new label: `site.name=roaming` already says it.
- Forbid every service without a reservation: it would exclude the light stateless services the node is for.

## Consequences

- A second roaming node is excluded from the same services without another change.
- Container metrics from cAdvisor are missing for a roaming node. Host metrics and container health remain.
- Images and stopped containers on it are not pruned by the cluster. Its disk needs its owner's attention.
- Stateless services without reservations may still land there and are moved when it drains.

## Verification

`tests/test_roaming_node_placement.py` holds the constraints. After deployment: `docker service ls` shows the global services at their expected count, and the task history of the other nodes shows no lost `disk-cleanup`. 
`disk-cleanup` prunes images only on nodes that publish `node_retention_protected_images_ok`, so deploy node-retention 0.17.0 first.

**`factorio` is not deployed with the rest.** Two workers hold different worlds in a volume of the same name, and the owner has to choose. Before the deploy, copy both saves elsewhere. Afterwards the log must load the same file name, and the map must open. A checksum does not prove anything, because the server saves the map when it stops.
