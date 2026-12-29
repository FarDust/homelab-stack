# A split Keycloak pair is detected by its own metrics

Status: accepted, 2026-12-24. Adds to [keycloak_two_instances_adr.md](keycloak_two_instances_adr.md).

## Context

On 2026-12-24 at 05:00:58 UTC the Keycloak instance on the build node dropped the other one while that node was swapping heavily. It went on alone, with a cluster view of one member. The instance on the manager did not notice and kept its view of two. It then waited 15 s for answers that never came, on every operation that needs an entry the other one owned.

- Logins signed with a private key failed (13 of one client in 15 minutes), because Keycloak checks in the shared cache that each signed request is used once. Client-secret logins do not use that entry, and both blackbox probes kept passing.
- **Traffic went to the broken instance.** With two coordinators in the ping table, the cluster health check of Keycloak 26.4.7 calls the one with the lowest address healthy and the other one down. It does not look at whether the cache works. Here the lowest address was the broken one, so Traefik dropped the working instance at 05:07:16.
- The redundancy warning did fire, from about 05:11, and its text said login still worked. Nobody acted on it.

Stopping the broken instance at 05:43:14 solved it. Public requests failed for about 18 s, and both were one cluster again at 05:45:00.

## Decision

1. Prometheus scrapes the management port of each instance and keeps two families: the cluster size each instance sees, and the server errors by route.
2. `identity_cluster_split` (critical) fires when any instance has seen fewer than two members for 3 minutes, or when there are no metrics. An orderly restart brings an instance back in 45 to 95 s, so it does not fire then.
3. `identity_token_server_errors` (critical) fires at three or more server errors of the token endpoint in 10 minutes. It covers causes other than a split.
4. The text of `identity_redundancy_lost` no longer says that login works. It asks for a login test and a comparison of the cluster views.
5. Both new alerts are Grafana rules on Prometheus recording rules, like the other login alerts, so they do not need Alertmanager.

Readiness does not change. No Keycloak option selects another rule for the healthy side.

## What to do when it fires

1. Read the last `ISPN000094` line in the log of both instances: it lists the members each one sees.
2. The broken instance is the one that logs `TimeoutException`, and it can be the one Traefik uses. The other one must log `Keycloak database connections async health check` as `UP`.
3. Stop only the broken one: `docker stop -t 60 <its container>`. Swarm replaces it.
4. Check that both logs show the same view of two members. If they do not, stop there and find out why.

## Alternatives

- **Restart an instance that is alone automatically.** Rejected for now: the health data names the wrong instance in this case, and a slow database looks similar.
- **A readiness check of our own that writes to the cache.** It needs a Keycloak extension that has to be maintained across upgrades. Worth it if this happens again.
- **Upgrade to 26.8.** Its fix for [a coordinator that left](https://github.com/keycloak/keycloak/issues/55236) covers an instance that stopped writing to the ping table. The broken one here kept running, so that fix would probably not have helped. The upgrade also stops both instances once.
- **Longer failure detection.** Would hide short stalls and delay the reaction to a real loss.

## Not known

Why the two did not merge again in 42 minutes. JGroups normally merges two groups that can reach each other. Capture `vendor_jgroups_merge3_*` from both instances before stopping one if this happens again.

## Verification

- `tests/test_keycloak_split_detection.py`, `tests/test_identity_login_alert.py`, and the rule tests, which replay the view sizes of 2026-12-24:

  ```bash
  docker run --rm -v "$PWD/stacks/main/configs/prometheus:/rules:ro" -v "$PWD/tests/prometheus:/tests:ro" \
    --entrypoint promtool prom/prometheus:v3.10.0 test rules /tests/keycloak-split-alerts.test.yml
  ```

- Live, after the deploy: `identity_login:cluster:state` is 1 and two `vendor_cluster_size{job="keycloak"}` series exist.

## Rollout and rollback

Deploy `prometheus` first and check both states, then `grafana`: missing data raises the alert. Use `--bump-config` for both, because their configuration files change and Swarm does not accept new content under a name that is already in use. To roll back, add both rule identifiers to `deleteRules`, deploy `grafana`, then revert the Prometheus part.
