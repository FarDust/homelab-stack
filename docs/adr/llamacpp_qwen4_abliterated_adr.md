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
6. Client path (decision, supersedes the first draft that skipped LiteLLM): the dual path is the decision. OpenChamber and OpenCode reach each model both through LiteLLM (`qwen4-35b-a3b-abliterated`, `qwen4-35b-a3b`, with `disable_background_health_check: true` and `health_check_skip_disabled_background_models: true` so the gateway never wakes the engine) and directly against the Traefik/Sablier route. Both paths wake through Sablier.
7. Competitor: the original model `unsloth/Qwen4-35B-A3B-GGUF` runs as `llamacpp-qwen4-unsloth` with the same image, flags and quantisation, in its own Sablier group. Both services share the one 5090, so only one is awake at a time; Sablier sleeps the idle one after 10 minutes.
8. Final flags: `--jinja --ctx-size 65536 --n-cpu-moe 22 --n-gpu-layers 99 --flash-attn on --parallel 1 --load-mode mmap --lazy-mode on -ot per_layer_token_embd=CPU --spec-type draft-mtp --spec-draft-n-max 2`. The 64k context is required because OpenCode sends about 61k tokens of system prompt and tool definitions; at 8192 it fails with "request exceeds the available context size". With 65536 tokens, 22 CPU expert layers load on the shared card (about 10.5 GB of VRAM); 12 layers fail to create the context.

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

Measured on 2026-12-22 on the RTX 5090 node, `UD-IQ2_M`, MTP on, same image digest for both models.

| Metric | Abliterated, direct | Abliterated, LiteLLM | Original (Unsloth), direct | Original, LiteLLM |
| --- | --- | --- | --- | --- |
| Prefill, 2.9k prompt tokens | 246 to 287 tok/s | not clean | 1168 tok/s (warm) | 19 tok/s (cold cache) |
| Decode | 12 to 24 tok/s | similar | 20.6 tok/s | 5.1 tok/s (first run) |
| Stream TTFT | 2.3 s (11.9 s cold prompt) | 2.8 s | 2.2 s | 4.4 s |
| Tools: single, multi-step, parallel | pass | pass | pass | pass |
| Tools: malformed-argument recovery | partial (retries with `path`) | partial | partial | partial |
| Tools: 20 repeats | 20/20 | 20/20 | 20/20 | 20/20 |
| Prompts: Spanish, coding, instruction, retrieval | pass | pass | pass | not run |
| Cold wake via Sablier | 439 s (two OOM restarts first) | - | 76 s | - |

Sablier: a POST to the route scaled the service from 0 to 1 and held the request until `/health` passed; a `GET /v1/models` on the cold service returned 502 in 3.8 s and left replicas at 0. The abliterated service returned to 0/0 at 20:05 UTC, about 10 minutes after its last request (`instance expired` in the Sablier log).

LiteLLM overhead: tool-battery outcomes are identical on both paths; the timing columns are not a clean comparison because LiteLLM runs were taken at different cache states. The gateway adds one hop and no failures were observed.

Limits of this verification:

- vLLM, SGLang, ik_llama.cpp, the 3-bit rows and Q4/Q5 rows were not run: the guest root disk had 9 to 11 GB free and Windows commit free fell to 7.4 GB. llama.cpp mainline is the default because it is the only runtime with verified Qwen4 support here.
- Equal-footprint quantisation pairs were not run for the same reason.
- The low-VRAM profile measured is `--n-cpu-moe 20` at 8k context (about 9 GB of VRAM); 12 layers on the GPU is faster but fails to allocate when ComfyUI holds memory.
- The real OpenCode run with a read tool failed at an 8192 context (101k tokens requested). At 65536 it passed through the direct route: `opencode run` called the read tool on `notes.txt` and returned the file's codename (wake plus run took 13 minutes at 21:18 to 21:31 UTC). The node's WSL VM was re-created twice during that window (Hyper-V switch events 18:21 and 18:25 Santiago time) and the Swarm node showed Down for several minutes; the cause is not established and is tracked with the WSL panic lane.
- Default recommendation: the original Unsloth model for general use (equal tool results, faster cold wake in this run); the abliterated model stays installed and served as published for the cases that need it.

## Rollback

`uv run cluster-utils deploy service llamacpp-qwen4 --compose-file stacks/llms/governance.yml --stack-name llms-governance` after reverting the commit, or `docker service rm llms-governance_llamacpp-qwen4` on the manager; the weights are removed with `alc rm /var/lib/ai-models/qwen4-35b-a3b-abliterated` on the node only after the operator agrees.
