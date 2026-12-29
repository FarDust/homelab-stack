# Apps stack (Swarm)

Homelab-owned compose for application-style services.

## Scope (what belongs in `stacks/apps/`)

- **Belongs here:** **First-party application stacks** you treat as products: packaged app bundles (e.g. Supabase) and **`web.yml`** for site or app frontends outside the core platform compose files.
- **Add a compose file here** when you are deploying an **application** or **multi-service app bundle** as its own Swarm stack, separate from edge routing and shared databases in **`main-*`**.

- **[supabase.yml](supabase.yml)**: Supabase on Docker Swarm for this environment.
- **[dist.yml](dist.yml)**: internal app-distribution origin (`apps-dist`), see [the ADR](../../docs/adr/app_distribution_internal_adr.md).
- **[image-review.yml](image-review.yml)**: the Image Review API (agents publish image sets, the owner reviews them on the phone), one replica, tailnet-only on `review.${LOCAL_DOMAIN}`; it validates Keycloak tokens itself and keeps state in its own PostgreSQL database (created with `cluster-utils db`). Application repository: `FarDust/minecraft-render-review` (`service/`, `docs/adr/image_delivery_adr.md`).
- **[image-review-web.yml](image-review-web.yml)**: the Image Review web client (static Flutter build behind nginx, runtime `config.json` from `RR_*` variables), tailnet-only on `review-app.${LOCAL_DOMAIN}`; the browser calls the API and Keycloak directly, so `image-review.yml` allows exactly that origin through a Traefik CORS middleware. Application repository: `FarDust/minecraft-render-review` (`app/`).
- **[inpainter-web.yml](inpainter-web.yml)**: the Inpainter web client (static Flutter build behind nginx, runtime `config.json` from `IL_*` variables and the Unleash frontend token as a Swarm secret), tailnet-only on `inpainter-app.${LOCAL_DOMAIN}`; the browser calls ComfyUI (`stacks/vision/generation.yml`), the flag service preflight (`stacks/main/feature-flags.yml`) and Keycloak directly, so those routers allow exactly that origin through Traefik CORS middlewares. Application repository: `FarDust/inpainter-launcher` (`app/`, `docker/web`).
- **[japan-trip-api.yml](japan-trip-api.yml)**, **[japan-trip-realtime.yml](japan-trip-realtime.yml)**, **[japan-trip-mcp.yml](japan-trip-mcp.yml)**, **[japan-trip-assistant.yml](japan-trip-assistant.yml)**, **[japan-trip-backend.yml](japan-trip-backend.yml)**: the shared trip application's API (PostgREST), realtime events (Centrifugo), MCP server, trip assistant (place lookup only) and application backend (FastAPI, `/api/v2`, meals plugin; no data of its own, rollback is removing the stack), all tailnet-only on the private application host; decisions live in the application repository's ADRs.
- **[finance-compass.yml](finance-compass.yml)**: the private finance report API (FastAPI, one replica), tailnet-only on its private host; it validates Keycloak access tokens itself, reads with a read-only database role from a versioned Swarm secret and leaves schema migrations to a one-shot owner-role job. Decisions live in the application repository.
- **[opengym.yml](opengym.yml)**: openGym, a workout tracker (upstream `DuarteSantos8/openGym`), tailnet-only on `opengym.${LOCAL_DOMAIN}` with its own Keycloak sign-in. Its data are files on one node, copied to RustFS by [`tools/opengym-keeper`](../../tools/opengym-keeper/README.md) and moved with [`tools/opengym-ops`](../../tools/opengym-ops/README.md); see [the ADR](../../docs/adr/opengym_stack_adr.md).
- **[web.yml](web.yml)**: Web frontends or related apps as defined in compose.

Upstream Supabase **reference** material (docker templates, etc.) is vendored as a git submodule at [`../main/configs/supabase`](../main/configs/supabase) (`supabase/supabase` upstream). **Do not commit edits inside that submodule path** here; bump the submodule pointer when you intentionally upgrade vendor content.

## Deploy

Swarm stack names follow `apps-<filename>`: `stacks/apps/supabase.yml` → **`apps-supabase`**, `stacks/apps/web.yml` → **`apps-web`**. From the repo root: `set -a; source .env; set +a` then `uv run cluster-utils deploy --help` (see [AGENTS.md](../../AGENTS.md)).
