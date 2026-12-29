# OpenBao opens itself after a restart: the Trust Agent, with a static-key seal as the alternative

Status: revised 2026-12-29. The alerts are live. The Trust Agent unsealer ships switched off. Turning it on, upgrading OpenBao and changing its seal each wait for the operator's approval.

## Context

OpenBao runs as one Swarm task with `storage "file"` and a Shamir seal. It starts sealed after every restart, and Swarm replaces the task whenever the storage worker loses its session with the manager. Until somebody unseals it, every custody route of the Trust Agent answers 502 or 503, while the Trust Agent's `/health`, which is liveness only, stays 200.

Reducing the worker's stalls is separate work. A restart must be harmless in any case.

## Decision

1. The alerts below, already deployed. They work with any version and seal.
2. **The Trust Agent owns unsealing.** A separate process of the Trust Agent, `openbao-unsealer`, watches the seal status and opens the store after a restart with the existing shares. It writes an audit line for each action, and a Grafana rule reports it.
3. Upgrade OpenBao from 2.1.0 to 2.6.6 as separate work, for its security fixes. The unsealer works on both versions.
4. The static-key seal stays prepared as the alternative.

This replaces the first version of this decision, which chose the static key.

### Why the Trust Agent first

- It works on the version that runs today and changes nothing in the store. One setting switches it off.
- Every backup keeps opening with the shares. A static key would add a second secret whose loss makes the store and its later backups unrecoverable.
- It is the operator's preference that the Trust Agent has this task.
- The unsealer needs neither Keycloak nor anything stored in OpenBao, and it runs on a different node than the store.

It costs a few seconds more per restart than a static key, and one more process to keep running. If that process is down, the store stays sealed and `OpenBaoSealed` fires.

The process leaves the store sealed when somebody sealed it on purpose, when the shares are refused, after 5 attempts in 30 minutes (until the 30 minutes have passed), and while a seal migration is pending. **To keep the store sealed, scale the unsealer to 0 first.** Its memory of a deliberate seal lasts only while it runs: after its own restart, a sealed store is opened like any other.

### Switching the unsealer on and off

The stack is `stacks/main/openbao-unsealer.yml`. It is separate so that deploying it never restarts the Trust Agent or the store. It ships with `OPENBAO_UNSEALER_ENABLED=false`, zero replicas and a placeholder input file.

- **On:** use a `TRUST_AGENT_IMAGE` of version 0.19.0 or later, because older images do not contain the process. Set `OPENBAO_UNSEALER_INPUT_FILE`, a new `OPENBAO_UNSEALER_INPUT_VERSION`, `OPENBAO_UNSEALER_ENABLED=true` and `OPENBAO_UNSEALER_REPLICAS=1`, then deploy the service. The private Trust Agent repository describes the input.
- **Off:** `docker service scale main-openbao-unsealer_openbao-unsealer=0`. The store stays as it is, and the manual operation keeps working.

## The alternative: a static-key seal

1. Upgrade to 2.6.6, keeping the shares and the file storage.
2. Move the seal from the shares to a [static key](https://openbao.org/docs/configuration/seal/static/): 32 random bytes, delivered as a Swarm secret, used as AES-256-GCM. A copy of the key stays in the operator's password manager.
3. Keep the five shares for good. They become the recovery shares: the rollback and any later change of seal need them, and they open the backups taken before the change.

Two windows, at least a day apart, so that a problem has one possible cause.

### Why not 2.7

[2.7.0 removed the `file` backend](https://openbao.org/community/release-notes/2-7-0/) from the server, so going there means a storage migration as well. 2.6.6 is the last 2.6 release today, and it does not have the advisories fixed only in 2.7.4. The storage migration and 2.7 are therefore the next step, not an optional one. The static seal stays built in there.

## Options

| | Static key | Cloud KMS (GCP) | Transit seal on a second OpenBao | Trust Agent unsealer |
| --- | --- | --- | --- | --- |
| Available in 2.1.0 | No, from 2.4.0 | Yes, built in up to 2.6; an external plugin from 2.7 | Yes, built in in all versions | Yes |
| Who holds what | Swarm holds the key (encrypted Raft log; memory of the node running the task). Operator: key copy and shares | Google holds the key. The storage node holds a service-account credential that can use it | The second node holds the transit key and its own shares. The storage node holds a token | The unsealer process holds the threshold of shares. Operator: all of them |
| Attacker on the manager | Gets the key | Gets the credential and can ask KMS to decrypt; revocable | Gets the token; can decrypt while the second node answers | Gets the shares, if the unsealer runs there |
| Attacker on the storage node, running | Everything: an open store has its root key in memory. The same holds for every option | Same | Same | Same |
| Stolen storage disk, powered off | Ciphertext only: Swarm mounts secrets in memory | Ciphertext, if the credential is also a Swarm secret | Ciphertext, same condition | Ciphertext |
| Attacker on the other party | None exists | Google, or an administrator of the project, can decrypt a stolen copy, and can destroy the key | Transit key; needs a copy of the store too | Needs a copy of the store or network access |
| No internet | Works | A restart stays sealed until it returns; a running store continues | Works if the nodes reach each other | Works if the ingress and the unsealer are up |
| Provider down | No provider | As above | A restart stays sealed. The second store also starts sealed after its own restart, unless it gets a seal of its own | No provider. A restart stays sealed while the unsealer is down |
| Monthly cost (list price) | 0 | 0.06 USD per active software key version plus 0.03 USD per 10,000 operations; 1 USD per version for an HSM key | 0, plus one more service to run, back up and upgrade | 0, plus a small process to keep |
| Post-quantum | AES-256; no public-key step protects the key | AES-256 key, but the wrapped key crosses TLS, so the hop needs a hybrid key exchange | Same TLS concern, inside the private network | Shares cross TLS on each unseal |
| Restore from backup | Store copy and seal key. The shares do not open it | Store copy, a credential and the KMS key. A destroyed key version is lost for good after its waiting period (30 days by default) | Store copy and a working second store | Store copy and shares |

Sources: the OpenBao documentation at the tags `v2.1.0`, `v2.6.6` and `v2.7.4` ([seal concepts](https://openbao.org/docs/concepts/seal/), [transit](https://openbao.org/docs/configuration/seal/transit/), [gcpckms](https://openbao.org/docs/configuration/seal/gcpckms/)), [Docker secrets](https://docs.docker.com/engine/swarm/secrets/), [Cloud KMS pricing](https://cloud.google.com/kms/pricing) and [key destruction](https://docs.cloud.google.com/kms/docs/destroy-restore).

### Why a static key rather than a provider

- It adds no new trusted party. Whoever controls the Swarm manager decides which image and command run over the store, so the manager is inside its trust boundary with any seal.
- It needs no internet, no second service and no account, so a cold start of the cluster depends only on the cluster.
- OpenBao recommends this seal only where a source of trust already exists to deliver the key. Swarm secrets, controlled by the manager, are that source here.

What it does not give, and Cloud KMS does: revoking the key from outside after a node is stolen, and an outside log of each use. If either matters more than starting without internet, choose Cloud KMS. It can be applied to 2.1.0 without an upgrade, but from 2.7 it needs the external plugin.

Transit is rejected because it moves the same question to a second store.

### Risk to accept with the static key

**If every copy of the seal key is lost, the store and all backups made after the change are lost.** The shares do not help. The password-manager copy is therefore a precondition, and it is checked before the migration.

## Alerts

The blackbox exporter asks the health route with `sealedcode=299`, so a sealed store cannot be confused with an ingress that answers 503 because the task is missing.

| Alert | Condition |
| --- | --- |
| `OpenBaoSealed` | sealed for 1 minute |
| `TrustAgentHealthyStoreSealed` | the Trust Agent answers its health route while the store is sealed, for 1 minute |
| `OpenBaoSealUnknown` | no usable answer from either probe for 5 minutes |

Grafana evaluates the same recorded states and sends them to the broadcast contact point, as in [the login alert](identity_login_alert_adr.md). A restart that opens itself within a minute sends nothing.

Files: `blackbox.yml` (module `openbao_unsealed`), `alert.rules` (group `openbao-seal`), `behavioral_rules.yml` (group `OpenBao seal alerts`), and two targets in the private targets file, with a template in `examples/homelab-private/`.

A stalling node often stops answering just after it seals. `openbao_seal:held:state` therefore keeps the sealed state through unknown answers for up to 10 minutes, and the two critical Grafana rules keep their last state when a query fails.

Rollout order: `blackbox-exporter`; the private targets file and `prometheus`; check that `openbao_seal:probe:state` and `trust_agent:custody:state` are both 1; then `grafana`. Use `--bump-config` when the current `CONFIG_VERSION` already exists in Swarm, because its configs are immutable.

To remove the alerts, delete the group from `behavioral_rules.yml`, add the uids `openbao_sealed`, `trust_agent_healthy_store_sealed`, `openbao_seal_unknown` and `openbao_unsealer_acted` to `deleteRules`, and deploy `grafana` first. Grafana keeps provisioned rules in its database otherwise.

## Migration to the static key

Use `cluster-utils deploy service` for the one service. A deploy of the whole identity stack also restarts the Keycloak database.

**Before anything**

- The alerts are live, and the last volume backup and its restore check passed.
- The operation that submits shares can send `migrate: true`. This needs Trust Agent 0.19.0 and cluster-utils 0.12.0. The unsealer must be scaled to 0 during the migration.

- An administrator can log in to OpenBao without the shares. From 2.5 the unauthenticated `rekey` and `generate-root` routes are closed by default, so shares alone no longer produce a root token. If no such login exists, create it before the upgrade.

**Copying the data volume** (used in both windows). The volume is local to one worker, so run this there:

1. Find the node with `docker service ps <service>`, then `docker service scale <service>=0`. Wait until `docker ps` on that node shows no OpenBao container.
2. Copy into a new, empty volume and compare:

   ```bash
   docker volume create <copy>
   docker run --rm -v <data>:/from:ro -v <copy>:/to alpine sh -c 'cp -a /from/. /to/ && diff -r /from /to'
   ```

**Window 1, upgrade** (a few minutes without custody)

1. Stop the service and copy the volume as above. Set the image to `quay.io/openbao/openbao:2.6.6@sha256:91f37e006ca5a1ea274b146c5406e2abfb67e5338267ce56c0874285879d9e2d` and deploy with one replica.
2. Unseal with three shares through the Trust Agent.
3. Check the version, a Trust Agent custody read, and that both states are 1.

**Window 2, seal**

1. Create the key on the manager: `openssl rand -out <secrets-dir>/openbao/static_seal_key 32`, mode 0400. The operator saves its base64 form in the password manager. Decode that copy and compare SHA-256 fingerprints before going on.
2. Change the `vault` service in `stacks/main/identity.yml`:

   ```yaml
       secrets:
         - source: openbao_static_seal_key
           target: openbao_static_seal_key
           uid: "0"
           gid: "0"
           mode: 0400
   # top level
   secrets:
     openbao_static_seal_key:
       name: openbao_static_seal_key-1
       file: ../../secrets/openbao/static_seal_key
   configs:
     openbao_config:
       name: openbao_config_static-${CONFIG_VERSION:-0}
       file: ./configs/openbao/config.static-seal.hcl
   ```

3. Stop the service, copy the volume as above, deploy with one replica. The seal status must show `migration: true`.
4. Submit three shares with `migrate: true`. The seal type must become `static`.
5. Check a custody read, then restart the task once. The health route must return 200 with nobody acting.
6. After the next scheduled backup, restore it into an isolated container with the password-manager copy of the key.
7. The five shares are now the recovery shares. Never discard them, and custody them as the [environment contract](env_contract_adr.md) says for tier 0.

A sealed container keeps running, so Swarm's automatic rollback does not trigger while the store waits for shares.

## Rollback of the static key

- **After the seal change:** keep the secret mounted and point the config at the rollback file, under a new name because Swarm configs are immutable:

  ```yaml
  configs:
    openbao_config:
      name: openbao_config_static_rollback-${CONFIG_VERSION:-0}
      file: ./configs/openbao/config.static-seal-rollback.hcl
  ```

  Deploy, submit three shares with `migrate: true`, and check that the store opens. Then restore the original `openbao_config` entry, remove the secret from the service, deploy, and unseal with the shares. Do not go back to `config.hcl` directly: the store would stay closed. Keep the key as long as any backup made under it exists.
- **After the upgrade, or if the above fails:** scale the service to 0 and restore the volume copy from that window on the same node. Empty the volume first, or entries written since the copy stay mixed with the old ones:

  ```bash
  docker run --rm -v <copy>:/from:ro -v <data>:/to alpine sh -c 'find /to -mindepth 1 -delete && cp -a /from/. /to/ && diff -r /from /to'
  ```

  Then deploy the previous image and configuration with one replica, and unseal with the shares. Writes made since the copy are lost, so check custody soon after each window. Starting 2.1.0 on data that 2.6.6 has written is not part of this plan and was not tested.

## Verification of the static key

`scripts/openbao_seal_drill.py` rehearses all of this on throwaway containers with generated keys. It mounts the configuration files of this repository and the Trust Agent's real policy and JWT role:

```bash
uv run --script scripts/openbao_seal_drill.py --report report.json
```

Result on 2026-12-29, on a Linux node with rootless Docker:

| Step | Result |
| --- | --- |
| 2.1.0 with shares, restarted | sealed; the probe reports 299 |
| Upgrade to 2.6.6 | opens with the same shares; JWT login, policy and secret unchanged; the unauthenticated `generate-root` route closes |
| Migration to the static key | done with three shares and `migrate: true`; a share without the flag is refused |
| Restart, and SIGKILL followed by a new container | unsealed in under a second, with nobody acting |
| Copy of the running store in a new container | opens with the key; stays closed with a wrong key or none. Under the shares-only configuration 2.6.6 refuses to start, so the shares cannot even be submitted |
| Rollback to shares | works; the key is no longer needed |
| Copies taken before each change, restored over the used volume | open with the shares, the first one on 2.1.0 |
| 2.7.4 after a file to PebbleDB migration | opens with the same key |

The store in the drill is almost empty, so the times say nothing about the real one. The drill does not cover Swarm secret delivery, the ingress or Keycloak.

Rule tests: `tests/prometheus/openbao-seal-alerts.test.yml` (promtool, in CI) and `tests/test_openbao_seal.py`.

The unsealer has its own rehearsal in the Trust Agent repository, `scripts/openbao_unsealer_drill.py`.
