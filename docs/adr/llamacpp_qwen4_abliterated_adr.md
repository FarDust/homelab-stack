# llama.cpp serves Qwen4 35B-A3B abliterated behind Sablier

Date: 2026-12-22

## Context

The operator asked for the community model `huihui-ai/Huihui-Qwen4-35B-A3B-abliterated-GGUF` as its own AI service on the RTX 5090 node, outside Ollama, under the same scale-to-zero rules as `vllm-gemma4` (`docs/adr/vllm_gemma4_read_routes_adr.md`).

Vetting evidence (Hugging Face Hub, 2026-12-22):

- Repository `huihui-ai/Huihui-Qwen4-35B-A3B-abliterated-GGUF`, licence Apache-2.0 (same as the base `Qwen/Qwen4-35B-A3B`), about 3.6 M downloads and 787 likes, updated 2026-12-13, GGUF architecture `qwen4_moe`.
- The `unsloth/` quantisations are the upstream `unsloth/Qwen4-35B-A3B-GGUF` files with the abliterated weights written into shard 1: for `UD-IQ2_M`, shard 1 differs from upstream (sha256 `25280f8d...15c71e4` here, `8d1e8959...1327cd` upstream) while shard 2 is identical (`419b9385...c4b4`). Shard 2 is 11.5 GB in every quantisation.
- Runtime support: llama.cpp `v1.2.0` (released 2026-12-16) contains `src/models/qwen4exp.cpp` and the chat template `models/templates/Qwen4-35B-A3B.jinja`.
- The model is served as published. The deployment adds no system prompt, grammar, filter, wrapper or extra limit; `tests/test_llamacpp_qwen4.py` rejects those flags.

Node facts measured on 2026-12-22: RTX 5090 with 32 607 MiB, 13 628 MiB already used by the desktop and ComfyUI; Windows commit free 10 GB of 74 GB and 1 GB free RAM; WSL guest 15 GB RAM; Docker data root `/srv/docker-data` 13 GB free (92 % used); guest root disk `/` 48 GB free.

## Decision

1. Run the official `ghcr.io/ggml-org/llama.cpp:server-cuda13` image, pinned by index digest, as service `llamacpp-qwen4` in `stacks/llms/governance.yml` (stack `llms-governance`). No custom image (stack rule: official upstream images).
2. Scale to zero like vLLM: `replicas: 0` in compose, Sablier group `llamacpp-qwen4`, a blocking middleware `load-llamacpp-qwen4` defined by service labels (session 10 min, blocking timeout 10 min) so the shared Traefik static config is untouched, a read router (`GET`/`HEAD`, priority 100, no middleware) so polls never wake the engine, and a container health check on `/health` so Sablier reports ready only when the model serves. `start_period` (480 s) ends before the 10 minute blocking timeout.
3. Placement by labels `gpu == true` and `gpu.model == rtx5090`; no hostname pins.
4. Weights: quantisation `UD-IQ2_M` (26.6 GB in two shards). Stored on the node's own guest disk at `/var/lib/ai-models/qwen4-35b-a3b-abliterated`, mounted read-only through a local-driver bind volume whose directory is an environment default. Not on Windows drives, not in the Docker data root (13 GB free), not on the rclone bucket (egress).
5. Flags: `--jinja` (tool calling), `--flash-attn on`, `--parallel 1`, `--n-gpu-layers 99`, expert placement and context set from the measurements below.
   Memory budget: limit 8G, reservation 2G. The weights are memory-mapped file pages (reclaimable page cache) and the engram table is read lazily from disk, so the resident set is the CPU-side experts plus buffers. Swarm has no per-task swap knob; the intended swap budget is none, so the limit protects the host commit rather than relying on swap.
6. Client path: OpenChamber and OpenCode call the Traefik route directly (`/v1/chat/completions`, OpenAI-compatible); the LiteLLM route is not added. See Alternatives and Verification.

## Quantisation choice

| Quantisation | Total size | Fits |
| --- | --- | --- |
| UD-IQ1_M | 22.3 GB | quality loss at 1-bit class |
| UD-IQ2_M (chosen) | 26.6 GB | 5090 with a small context when the desktop leaves room |
| UD-IQ3_XXS | 28.7 GB | needs nearly the whole card |
| UD-Q3_K_XL | 30.9 GB | no headroom for ComfyUI |
| UD-Q4_K_M and up | 35 GB and up | cannot fit 32 GB |

The card is shared with the desktop and ComfyUI (13.6 GB in use at the measurement), and host memory is tight (1 GB free RAM, 10 GB commit), so expert offload to CPU RAM is not a safe default. The smallest quantisation that is not a 1-bit class model keeps the weights on the GPU and leaves context headroom.

## Alternatives

- Ollama: rejected by the request; llama.cpp gets new architectures first.
- vLLM: GGUF support is experimental and the existing vLLM service needed 12 GB CPU offload that exhausted the host commit.
- LiteLLM route: LiteLLM's background and `/health` checks send real requests to each deployment and would wake the engine; the gateway adds a hop and a config bump with a gateway redeploy for every change. OpenChamber reaches the same OpenAI-compatible API directly, so the route is optional and skipped; it can be added later with `disable_background_health_check: true`.
- Model on the rclone bucket: first load reads about 27 GB from GCS (egress cost, see `gcs_egress_guard_adr.md`).
- Model on a Docker named volume: the Docker data root has 13 GB free.
- Sharing the `vllm-inference` Sablier group: a request for one model would wake the other on the same GPU.

## Consequences

- Cold start loads about 27 GB from the guest disk; the first request is held by Sablier until `/health` is ready.
- The model volume is node local state. It lives only on the GPU node (placement is label-bound to it); re-download with the commands in Verification.
- The node's guest disk holds 27 GB more; `/` was at 84 % before this change.
- Both Sablier groups can wake the single 5090; the shared-GPU rule is unchanged: the desktop comes first, and the memory numbers below are the bound.

## Verification

Filled in at deploy time; see the pull request description for the measured wake, completion, tokens per second, VRAM and sleep timings.

## Rollback

`uv run cluster-utils deploy service llamacpp-qwen4 --compose-file stacks/llms/governance.yml --stack-name llms-governance` after reverting the commit, or `docker service rm llms-governance_llamacpp-qwen4` on the manager; the weights are removed with `alc rm /var/lib/ai-models/qwen4-35b-a3b-abliterated` on the node only after the operator agrees.
