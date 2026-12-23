# LiteLLM routes to LM Studio on delta-flyer

Date: 2026-12-22 (entry), 2026-12-23 (wiring)

## Context

The operator runs LM Studio with `qwen4-35b-a3b@iq2_xxs` on the delta-flyer Mac. LM Studio requires a bearer token and is published to the tailnet only through `tailscale serve` (runbook: the `lmstudio-tailnet-endpoint` skill in agent-skills). The cluster reaches it through LiteLLM so that every client uses one gateway and one set of keys.

The repository is public, so the config carries no hostname or token: the endpoint comes from the environment and the token from a Swarm secret.

## Decision

1. `stacks/llms/configs/litellm/config.yaml` has `model_name: qwen4-35b-a3b-lmstudio` with `model: openai/qwen4-35b-a3b@iq2_xxs`, `api_base: os.environ/LMSTUDIO_DELTA_FLYER_API_BASE` and `api_key: os.environ/LMSTUDIO_DELTA_FLYER_API_KEY`. `disable_background_health_check: true` keeps gateway probes from waking the Mac's model.
2. **Token custody.** The token lives in OpenBao at `lmstudio/delta-flyer` (audience `lmstudio`), written once by the delta-flyer agent itself. The reader is the federated entity `cluster-litellm` of trust-agent (`federated_agent_identities_adr.md` in FarDust/trust-agent): Keycloak client `fed-cluster-litellm`, `private_key_jwt` with a key generated on the Swarm manager, claims `secret_paths: [lmstudio/delta-flyer]`, `audiences: [lmstudio]`, `write_paths: []`, 30 day TTL. At deploy time the manager runs `fedagent fetch lmstudio/delta-flyer --file secrets/litellm/lmstudio_delta_flyer_api_key` (mode 0600, value never printed). The stack mounts that file as the Swarm secret `litellm_lmstudio_delta_flyer_api_key-${CONFIG_VERSION}` (the same pattern as `litellm_mcp_gateway_oidc_client_secret`).
3. **No secret in arguments, variables, logs or prompts.** The entrypoint reads `/run/secrets/litellm_lmstudio_delta_flyer_api_key` into the process environment of the LiteLLM process only. The token is not an `environment:` entry of the stack and not a command argument.
4. **Fail closed.** `LMSTUDIO_DELTA_FLYER_API_BASE=${LMSTUDIO_DELTA_FLYER_API_BASE?err}` makes the render fail when the variable is unset. The entrypoint exits 78 (`EX_CONFIG`, no secret in the message) when the secret file is missing, empty or contains whitespace, or when the base is not `https://<host>/v1` without whitespace, so LiteLLM never starts with the variables unset and cannot resolve the entry to the default OpenAI endpoint. The endpoint value lives in the manager's `.env` (`config/env-contract.yaml`, required literal), not in the public repository.
5. Rotation of the token is a separate guarded workflow (create-once secret, `trust-security-router` credential-rotation rules): a new value means a new `CONFIG_VERSION` and a redeploy. The entity's 30 day TTL is renewed with an `federated_identity_update` carrying `renew: true`; an expired grant stops new deploys from fetching, the running service keeps its mounted secret.

## Alternatives

- Hardcode the tailnet hostname in the config: rejected, public repository.
- Reuse a static `api_key` string: rejected, LM Studio enforces authentication.
- Call LM Studio directly from clients: rejected, it bypasses gateway keys and fallbacks.
- Put the token in the stack `environment:`: rejected, it would appear in `docker service inspect` and the rendered stack.
- Run `fedagent exec` inside the LiteLLM container: rejected, it needs a private key and a new package inside an upstream image; the deploy host already holds custody, and the repository rule is generic upstream images.
- Write a bespoke trust-agent client: rejected (library-first); `fedagent` (trust-agent repository, built on PyJWT 5.7k stars, httpx 14k stars, Typer 17k stars, Rich 50k stars, all MIT/BSD) already owns enrollment, token exchange and the 0600 write.

## Consequences

- The route is unavailable while the Mac sleeps; callers need a fallback or a retry decision of their own.
- The deploy needs a fresh fetch only when the secret changes; the entity must be renewed before its TTL ends.
- Post-quantum position: the entity key is ES256 because Keycloak `private_key_jwt` offers no ML-DSA option (recorded in the trust-agent ADR); transport is TLS over the tailnet's WireGuard, and the secret rests in OpenBao under its 256-bit seal. No new public-key encryption to recipients is introduced here.
- Libraries and tools introduced: none new in this repository; `fedagent` 0.1.1 is first-party tooling of the trust-agent repository.

## Verification

`tests/test_litellm_lmstudio_delta_flyer.py` checks the entry, the environment-only endpoint, the Swarm secret wiring, the unset-endpoint render failure and runs the real entrypoint block under `sh` for a valid start and for ten refusals (empty, whitespace-only or whitespace-containing token, missing token file, unset base, empty base, http base, base without `/v1`, empty host, whitespace in the base), asserting exit 78 and that the value never appears in output. Live verification after deploy: one completion through `litellm.<domain>` for `qwen4-35b-a3b-lmstudio` that returns model text, with the key never printed.

Rollback: restore the previous `litellm` service image/spec digest recorded at deploy time (`cluster-utils deploy service`), or remove the model entry and redeploy; revoke the entity with `federated_identity_revoke` if custody is abandoned.
