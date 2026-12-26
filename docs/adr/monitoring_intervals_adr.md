# Monitoring reads cAdvisor every 30 s, Traefik and Prometheus every 15 s

Status: accepted, 2026-12-24.

## Context

The Swarm manager has two CPUs and averaged 70 to 85 % busy over two weeks. Monitoring is a large part of that. In a 10 minute recording on 2026-12-24 (05:37 to 05:47 UTC), cAdvisor used 15 % of one CPU, Prometheus 13 %, Traefik 11 % and Netdata 8 %.

- Prometheus read itself and Traefik every 5 s, the interval of an old sample configuration. Traefik returns 5,612 series each time, so this one job stored about 67,000 samples a minute.
- cAdvisor measured every container, and Prometheus read its 27,840 series on all nodes, every 15 s.

## Decision

| Job | Before | After |
|---|---|---|
| `traefik`, `prometheus` | 5 s | 15 s, the global default |
| `cadvisor`, scrape and `--housekeeping_interval` | 15 s | 30 s |

Every rate window must hold at least four scrapes. The 1 minute windows on `container_*` series become 2 minutes: the `Spike Radar 1h` alert and and the CPU panels of the Docker dashboard, whose window selector now starts at 2 minutes. Windows on Traefik and Prometheus series were already 2 minutes or longer. `tests/test_monitoring_intervals.py` checks this for later changes.

This removes about 115,000 samples a minute.

## Consequences

- A target that goes down is noticed up to 10 s later. `up` alerts wait minutes, so they fire at practically the same time.
- **Crash loops of very short tasks are harder to see through cAdvisor.** Two Grafana rules count the different tasks seen in 30 minutes. A task that lives less than 30 s can fall between two readings, more often than before. A task that restarts all the time is still counted often enough in 30 minutes, because the limits are 5 and 10 tasks.
- Peaks of container CPU and network shorter than 2 minutes look flatter in those panels.

## Alternatives

- Move monitoring to another node: Prometheus is tied to the manager by its data, and cAdvisor measures the node it runs on.
- Drop unused cAdvisor series: may save more, but every dashboard must be checked first.

## Verification and rollback

After the deploy, compare the CPU of `cadvisor`, `prometheus` and `traefik` on the manager over 10 minutes with the values above, and check that `Spike Radar 1h` has data.

Deploy `grafana` first (the wider windows work with both intervals), then `prometheus` and `cadvisor`. Roll back in the reverse order.
