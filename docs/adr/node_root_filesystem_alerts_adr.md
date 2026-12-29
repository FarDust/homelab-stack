# ADR: Root filesystem free-space alerts for every Swarm node

Date: 2026-11-27

## Context

On 2026-11-27 the root filesystem of frost-fang reached 93 percent used (5.9 GB free of 80 GB) because of unpruned uv caches, stale CI fallback worktrees and an unrotated syslog. Nothing alerted: the only filesystem signals were dashboard panels. This ADR adds the missing alert. It follows `docs/adr/grafana_managed_ingress_alert_routing_adr.md` (Grafana owns routing; rules are provisioned from `stacks/main/configs/grafana/provisioning/alerting/behavioral_rules.yml`; tier `core` goes to Telegram plus the n8n webhook).

## Decision

Add two rules to the group `Host resource alerts` (folder `Behavioral`, 60 s interval), evaluated on `node_filesystem_avail_bytes{job="node-exporter",mountpoint="/"}` for every node-exporter target (tmpfs, overlay, squashfs and ramfs excluded):

| Rule | Condition | For | Labels |
| --- | --- | --- | --- |
| `node_root_fs_low_free_pct` | free below 20 percent of the filesystem size AND below 50 GB AND at least 4 GB | 10 m | `severity=warning`, `tier=core`, `service=host-resources` |
| `node_root_fs_critical_free_bytes` | free below 4 GB (4e9 bytes) | 10 m | `severity=critical`, `tier=core`, `service=host-resources` |

The `nodename` label is joined from `node_uname_info` so messages name the node. `noDataState: OK` (a missing target is covered by `service_down`), `execErrState: Error`. The `node_uname_info` side of the join is reduced with `max by (instance, nodename)` so a restarted exporter cannot create a many-to-one match error. The critical threshold is `> -1` instead of `> 0` so a completely full filesystem (0 bytes available) still fires.

Why these numbers (measured through Grafana on 2026-11-27): root free was 14 percent (130 GB) on the 930 GB tralmor node, 16 percent (13.5 GB) on frost-fang and 3.4 percent (11 GB) on the gabriel-pc-wsl VHD. A pure 20 percent rule would page permanently for tralmor, where 130 GB is ample, so the warning also requires under 50 GB free. The warning excludes the critical range so one condition never raises both. Both use `tier=core` because the warning exists to be seen before the critical one, and the n8n-only `maintenance` tier is not read in time.

### Docker data disk of the storage node (2026-12-23, issue #129)

The storage node keeps `/var/lib/docker` on its own disk (492 GB, 92 percent used on 2026-12-23), with every node-local volume, the image store and the app repository. No rule covered it. Two rules in the same group read `node_filesystem_avail_bytes{mountpoint="/var/lib/docker"}`:

| Rule | Condition | For | Labels |
| --- | --- | --- | --- |
| `docker_data_fs_low_free_bytes` | 10 GB to 25 GB free | 30 m | `severity=warning`, `tier=core`, `service=host-resources` |
| `docker_data_fs_critical_free_bytes` | under 10 GB free | 10 m | `severity=critical`, `tier=core`, `service=host-resources` |

The disk had 41 GB free that day and 38 GB at its lowest of the previous seven days. A percentage rule would page all the time, because the disk runs near 90 percent by design. 25 GB is several image pulls plus a CI build cache; at 10 GB one large pull can fill the disk. The 30-minute wait of the warning lets a build finish and be pruned. The rules name the storage node because on the GPU node the same mountpoint is covered by its own disk budget.

### Fast rules for a disk that fills in minutes (2026-12-29)

On 2026-12-29 the root filesystem of the storage node went from 3.9 GB free to 0.35 GB in 4 minutes, while a job copied a 3.6 GB repository, and came back 2 minutes later. The 4 GB rule waits 10 minutes, so it stayed silent. Three more rules in the same group wait 1 minute:

| Rule | Condition | For | Labels |
| --- | --- | --- | --- |
| `node_root_fs_emergency_free_bytes` | `/` under 2.5 GB free, every node | 1 m | `severity=critical`, `tier=core`, `service=host-resources` |
| `docker_data_fs_emergency_free_bytes` | `/var/lib/docker` of the storage node under 5 GB free | 1 m | `severity=critical`, `tier=core`, `service=host-resources` |
| `docker_data_fs_exhausted_free_bytes` | `/var/lib/docker` of the storage node under 2 GB free | 1 m | `severity=critical`, `tier=core`, `service=host-resources` |

They fire together with the 10-minute rules on purpose: the slow rule says that space is short, the fast one says that a writer must be stopped now. With the 1-minute evaluation and the 30-second group wait a message leaves within about 3 minutes. A faster writer than the one above can still win; the job that writes must check the free space first.

The 2 GB rule asks for a different act: the cleaners are exhausted by then, and only the owner can decide about volumes and local images.

### Root reserve of the Docker data disk (2026-12-29)

ext4 keeps 5 percent of a filesystem for root unless told otherwise. On the storage node's 500 GiB Docker volume that was 25 GiB that databases, which run as their own users, could not use; no document gave a reason for it. The reserve is now 1 percent (5 GiB), which raised the space such processes see from 15.6 to 36.1 GB without deleting anything. `host-config/docker-data-filesystem/README.md` holds the command for a rebuilt node.

- The gain is margin, not room to fill: every threshold above stays in absolute bytes.
- 1 percent stays reserved so that dockerd and root can still work on a disk that users filled. 0 was rejected for that reason.
- `/` keeps its 5 percent, and the unassigned space of its volume group stays: it is the SSD's endurance reserve. Growing `/` into it was rejected.
- Rollback: the same command with `-m 5`.

## Alternatives

- Prometheus alert rules with the standalone Alertmanager: rejected by the ingress ADR (a second routing surface).
- `predict_linear` exhaustion alerts: valuable for bursty CI growth, deferred; the fixed thresholds are the requested minimum.
- Pure percentage warning: rejected for tralmor noise (above).

## Consequences

- At creation, frost-fang and gabriel-pc-wsl are in the warning range, so the warning fires: a true positive.
- Alert labels follow the standing schema (`severity`, `tier`, `service`, instance labels `instance`, `nodename`), so the n8n Notification Forwarder rebuild needs no special case.

## Verification

`alerting_manage_rules list` shows both rules after the Grafana redeploy; the expression was queried through Grafana first. A synthetic test temporarily lowers a rule threshold in Grafana (not in the repository) so it fires, confirms delivery to the Telegram contact point, then restores it. Rollback: remove the two rules from `behavioral_rules.yml`, bump `CONFIG_VERSION`, redeploy `grafana`.
