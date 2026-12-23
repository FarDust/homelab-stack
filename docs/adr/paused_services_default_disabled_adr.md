# Paused services deploy at zero replicas until a deliberate re-enable

## Context

On 2026-12-02 the live Swarm held five services at 0 desired replicas whose source declared one (`apps-supabase_kong`,
`llms-agents_hermes`, `llms-agents_honcho`, `main-maintenance_service-autoheal` and `main-uptime_kuma`), and the Honcho
deriver that belongs with Honcho is declared at one in the source but is not deployed at all.  A `cluster-utils deploy stack` of any of those stacks would have
scaled them to one silently: agents with state, possible model spend and a node-restarting helper, on a node
already under sustained CPU pressure. The drift was found during an incident review on 2026-12-02; none of them caused that incident.

Observed history (all read from the live specs, `PreviousSpec`, the repository and the reports; nothing was changed to read it):

| Service | Live now | Previous spec | Other evidence |
|---|---|---|---|
| `apps-supabase_kong` | 0 | 0 | listed as `0/0 (scaled down)` in a January 2026 health report; no consumer errors |
| `main-uptime_kuma` | 0 | 1 | already `0/0` in the 2026-03-09 baseline; Gatus in the same stack runs 1/1 |
| `llms-agents_hermes` | 0 | 1 | paused deliberately for a migration canary on 2026-08-26 (repository report `hermes-manager-paused-preflight`); stateful placement policy |
| `llms-agents_honcho` | 0 | 1 | Redis db 9 is claimed by both Honcho and a legacy Dokploy declaration: "resolve ownership before re-enabling" |
| `main-maintenance_service-autoheal` | 0 | 1 | the 2026-04-19 test logged no healing action |
| `llms-agents_honcho-deriver` | absent | n/a | source only |

Every service whose previous spec was 1 (`hermes`, `honcho`, `service-autoheal`, `kuma`, and the live-only `shepherd`) was changed to 0
in the same minute, 2026-11-06T22:53Z, the day of the Docker 29.9.3 upgrade, an ingress incident and the loss of a worker node.
`kong` and `dokploy` were already at 0. The actor is **unknown**: the crash-loop sentinel acts only on services
that opt in and none has the label, Docker events of that minute are not retained and no pause label exists.
The intent behind the 1 to 0 changes is therefore also unknown, except Hermes (a documented pause).

`main-maintenance_shepherd` and `dokploy` exist only in the live Swarm (no source) at 0; they are not touched here.

## Decision

1. Declare `replicas: 0` explicitly for the six services above, with a comment that points to this record. The service
   definitions, images, volumes, secret references, routes and placement stay in the source, so nothing is deleted
   and the stack deploy keeps the definitions current.
2. This is a **temporary pause that records the observed state**, not a decommissioning. Nothing here says the services are
   retired, and nothing starts them. Permanent retirement needs its own decision with an established intent.
3. Live-only `shepherd` and `dokploy` and their data are left as they are. `shepherd` also needs a security decision
   (it updates images by itself, against the digest pins, and an earlier security review flagged how it is configured).
4. Re-enabling is a source change that flips the replica count and records, in the same pull request, the checks below. The deployed five stay exactly as they run today; the not-deployed deriver would be created at zero, which starts nothing.

### Checks before a service is re-enabled

- **Any service:** name the consumer that needs it and the evidence that it is down today; check the node load first
  (a worker node held sustained CPU pressure for hours on 2026-12-02); deploy only that service through `cluster-utils`.
- **Hermes and Honcho:** the owner of the agent confirms resumption; placement stays on the node named by the stateful placement
  policy and its volumes are verified present; model spend and the GPU are not woken by the start; Honcho first resolves the
  Redis db 9 ownership with the legacy Dokploy declaration; the Traefik router `honcho` has a backend again only after that.
- **Kong:** the consumers of the Supabase API (`SUPABASE_URL` in the retrieval stack) are listed and the database they use is healthy.
- **Kuma:** decide against Gatus first; running both duplicates the same checks.
- **Service autoheal:** check its interaction with the crash-loop sentinel and the restart policies already in the stacks.

## Alternatives

- **Retire and delete them:** needs an established intent and a backup decision that nobody has made; rejected for now.
- **Leave the source at 1:** keeps the silent reactivation hazard that this change removes.
- **A per-service environment switch defaulting to 0:** adds variables to the env contract for six services; the replica
  literal is simpler and is exactly what the already retired Authelia blocks use.
- **Add the not-deployed `opencode` and `openhands` of the same stack:** they are not part of the paused set and their
  intent was not reviewed; they share the hazard (source 1, not live) and are recorded as a follow-up, not changed here.

## Consequences

- A deploy of these four stacks keeps the five deployed services at zero, as they run today, and creates the deriver at zero; no running availability changes.
- The pause is now visible in the source and in this record; the unknown actor of 2026-11-06 stays unknown.
- Reverting this change restores the silent reactivation on the next stack deploy.

## Verification

- `tests/test_paused_services.py` parses the four stacks and asserts the six services are replicated with `replicas: 0` and keep
  their image, that the comment sits inside each `deploy` block, that no other service of those stacks changed to zero, and that
  this record names each service in backticks and lists the re-enable checks. The live comparison below is separate evidence.
- The live specs were read before the change (desired replicas 0 for the five deployed services) and are re-read after
  merging; no unrelated stack is deployed to prove the value.
- Rollback: revert the pull request.
