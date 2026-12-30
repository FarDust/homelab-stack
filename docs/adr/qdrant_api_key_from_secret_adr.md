# Qdrant API key loaded from its secret at start

Date: 2026-12-29. Status: accepted.

## Context

The `qdrant` service of `stacks/main/storage.yml` requires an API key, and its two clients in `stacks/llms/governance.yml`
send one. The key is a Swarm secret. Qdrant documents `QDRANT__SERVICE__API_KEY` and `service.api_key` in its configuration
file, and no `_FILE` form for either: it ignores such a variable without a message.

## Decision

- The start command reads `/run/secrets/qdrant_api_key`, exports `QDRANT__SERVICE__API_KEY` and hands over to the entrypoint
  of the image. The shell substitution drops the final newline of the file, as `.env` does for the clients.
- An empty or missing secret stops the container with a message, so Qdrant does not start without a key.
- The image is pinned to v1.17.1 with its digest, so a deploy of this change does not also change the version.
- AnythingLLM uses `http://qdrant:6333` on the overlay network, like its other internal services. Its client library drops the
  default port of an `https://…:443` address and calls 6333, which is not published. Open WebUI keeps the HTTPS name.

## Alternatives

- The key in `environment:`: `docker service inspect` would print it.
- A rendered `config/local.yaml` as the secret: a second copy of the same key to keep in step with the clients.
- A forward-auth middleware in Traefik: the clients use an API key and cannot follow a browser login, and requests inside
  the overlay network would not pass through it.

## Consequences

- Requests need the key in the `api-key` header. Qdrant exempts `/`, `/healthz`, `/readyz`, `/livez` and the static files of
  its web UI under `/dashboard`, and on gRPC the two health checks. The Gatus checks use `/` and a TLS connection, so they
  do not change.
- The key is in the environment of the Qdrant process. It is not in the service definition, the container definition or
  the log.
- `/metrics` and `/telemetry` need the key too.
- The key is a shared symmetric value by the design of Qdrant; there is no post-quantum option to choose here. TLS ends at
  Traefik; between containers the key travels over the overlay network without TLS.

## Verification

- `tests/test_qdrant_api_key.py` runs the start command of the stack with a stand-in entrypoint.
- A disposable container of the pinned image with a synthetic key: `/collections`, `/telemetry`, `/metrics`, and creating or
  deleting a collection answer 401 without the key; listing answers 401 with a wrong one. `/`, `/healthz`, `/readyz` and
  `/livez` answer 200.
  With the key, listing and creating work, also after a restart.
- Before a deploy: the running image has the pinned digest, because Qdrant does not support downgrades, and the key that
  each client sends equals the secret (compare hashes).
- Deploy only this service. A deploy of the whole storage stack also restarts the shared PostgreSQL.
- After a deploy: 401 without the key, the same collections and point counts as before, and one query from each client.

## Rollback

Keep the image of any rollback at v1.17.1 with the digest above. A revision of the file from before this decision names
`latest`, which resolves to a newer version at deploy time, and Qdrant cannot go back from the storage of a newer version.
Do not roll the start command back alone, because that removes the key check: deploy a corrected file, or scale the service to 0
until there is one. A rollback of AnythingLLM keeps its image digest too, and changes only the address.
