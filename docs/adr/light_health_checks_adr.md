# Health checks do not start an interpreter

Status: accepted, 2026-12-24. See also [health_check_tolerance_adr.md](health_check_tolerance_adr.md).

## Context

The Swarm manager has two CPUs and averaged 70 to 85 % busy over two weeks. A 10 minute recording on 2026-12-24 showed that processes living only a moment used about a third of its capacity. Many were health checks that start Python or Node for one HTTP request. Supabase's checks ran every 5 and 10 s.

CPU time of one check, measured inside the running containers (mean of 5):

| Service | Interpreter | `bash` |
|---|---|---|
| Supabase meta | 213 ms | 2 ms |
| Supabase studio | 101 ms | 2 ms |
| Health tracker | 336 ms | 2 ms |
| Finance Compass | 358 ms | 3 ms |
| Japan trip backend | 406 ms | 3 ms |
| Trust agent | 131 ms | 3 ms |
| LiteLLM | 86 ms | 3 ms |

## Decision

- A check that asks one HTTP address uses the tool already in the image: `curl`, `wget`, or `bash` with `/dev/tcp`, as Keycloak does. It asks the same address and still needs status 200.
- The interval is 30 s where it was 5, 10 or 20 s. `rabbitmq-diagnostics` starts an Erlang node and takes about 3 s, and the queue worker's check runs application code, so both keep their command and run every 60 s.
- Supabase meta gets its own check here, because the image's default runs Node every 5 s.

For the seven services in the table this should save about 11 % of one CPU. The start of the check process by Docker itself is not included, so the real saving can differ; it is measured after the deploy.

## Consequences

- A hung service is noticed later: after about 90 s instead of 60 s for most, 3 min for RabbitMQ and the queue worker. A process that exits is still noticed at once.
- `bash` has no time limit of its own here. Docker's `timeout` ends a check that hangs.
- Checks built into our own images (`python -I -S`) are cheaper and stay as they are. Changing them needs new images.
- The health tracker's prediction worker keeps its Python check every 5 s. It normally has no running task, is placed on heavy nodes only, and the request that wakes it waits for the first healthy answer.
- A check of an image that loses `bash` fails, and the update rolls back or pauses.

## Verification

`tests/test_light_health_checks.py`. Each new command was run in its live container first. After the deploy, compare the CPU of short-lived processes on the manager over 10 minutes with the recording of 2026-12-24 05:37 to 05:47 UTC.

Rollback: revert and redeploy the service.
