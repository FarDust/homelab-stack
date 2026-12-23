# LiteLLM routes to LM Studio on delta-flyer

Date: 2026-12-22

## Context

The operator runs LM Studio with `qwen4-35b-a3b@iq2_xxs` on the delta-flyer Mac. LM Studio requires a bearer token and is published to the tailnet only through `tailscale serve` (runbook: the `lmstudio-tailnet-endpoint` skill in agent-skills). The cluster reaches it through LiteLLM so that every client uses one gateway and one set of keys.

The repository is public, so the config carries no hostname or token: both come from the environment.

## Decision

1. `stacks/llms/configs/litellm/config.yaml` gains `model_name: qwen4-35b-a3b-lmstudio` with `model: openai/qwen4-35b-a3b@iq2_xxs`, `api_base: os.environ/LMSTUDIO_DELTA_FLYER_API_BASE` and `api_key: os.environ/LMSTUDIO_DELTA_FLYER_API_KEY`. Background health checks stay off so gateway probes never wake the Mac's model.
2. The entry is dark until both variables exist in the `litellm` service environment. The token is delivered through trust-agent federated custody (`docs/adr` of FarDust/trust-agent, `federated_agent_identities_adr.md`): a reader entity with its own role fetches the token with `fedagent fetch` and the service receives it at start. The token is never written to the repository, the stack file or a Swarm config.
3. The stack change that wires the two variables and the reader entity is a follow-up. Deploy only after a real completion through the gateway succeeds.

## Alternatives

- Hardcode the tailnet hostname in the config: rejected, public repository.
- Reuse a static `api_key` string: rejected, LM Studio enforces authentication.
- Call LM Studio directly from clients: rejected, it bypasses gateway keys and fallbacks.

## Consequences

- Until the wiring lands, a request to `qwen4-35b-a3b-lmstudio` cannot succeed; the model must not be deployed to the gateway before that.
- Deploy this entry only together with the wiring. With the variables unset, LiteLLM may resolve the endpoint to its default OpenAI base and fail at request time, and the model is still listed by `/models`; a startup smoke test with both variables unset is part of the wiring change.
- The Mac sleeping makes the route unavailable; callers need a fallback or a retry decision of their own.

## Verification

`tests/test_litellm_lmstudio_delta_flyer.py` checks the entry, the environment-only endpoint and key, and that no literal token or hostname appears in it. Live verification after wiring: one completion through `litellm.<domain>` for the new model name.
