# ADR: ComfyUI releases idle models

## Superseding decision, 2026-12-25 (SCL, UTC-03)

The operator disallowed automatic model release. Keep `comfy-idle-release` at zero
replicas across deployments. A longer timer would still evict models. The
queue can retain GPU allocations between jobs; investigate peak host commit
and kernel allocations separately. Check rendered replicas and live desired
and running counts are zero. Restoring one replica needs an explicit reversal.
This supersedes the idle policy below; Whisper and generation flags are unchanged.

## Historical decision

Date: 2026-12-23 (19:00 Chile, UTC-3)

## Context

`comfy-gpu` keeps the models of the last job on the GPU until another job needs the room. On the
WSL2 GPU node, GPU memory is charged to the Windows commit of the VM almost one to one. Measured on
2026-12-23: 22.4 GB of VRAM in use was 20.5 GB of GPU commit, and `vmmemWSL` stood at 36 GB for a
guest limited to 15.5 GB of RAM. Host commit reached 99 % of its limit and the guest kernel
panicked at 21:19:22 UTC, 37 s after ComfyUI began loading the next checkpoint. Commit exhaustion is
the likely cause of the panic, not a proven one.

ComfyUI 0.47.0 has no idle-unload option (`comfy/cli_args.py`); it has `POST /free`.

The same panic showed a second defect: the last `llms-speech-gpu_whisper` task ended with exit code
0, and `restart_policy.condition: on-failure` does not replace a task that ended cleanly, so the
service stayed at 0/1.

## Decision

1. `comfy-idle-release`, a small service of the same stack, polls ComfyUI every 30 s and calls
   `POST /free` after 600 s without a queued, running or newly finished job, when torch holds at
   least 1 GiB. `COMFY_IDLE_RELEASE_S` changes the period.
2. ComfyUI's image, flags and generation defaults stay as they are.
3. The service runs off the ephemeral node, so it adds nothing to that node and survives its loss.
   Memory: 32M reserved, 64M limit; swap up to the same 64M (Docker's default), idle most of the time.
4. Whisper uses `restart_policy.condition: any`, with its delay and attempt limits unchanged. Five
   failed starts within ten minutes still exhaust the policy.

## Alternatives

- `--disable-smart-memory`, `--lowvram` or `--cache-none`: change how every generation runs.
- Stopping ComfyUI when idle through Sablier: also ends the web interface and its live connections.
- A custom node inside the image: ties a host-memory policy to image releases.
- A shorter period: a checkpoint load took 43 s to 4 min 40 s that day, so ten minutes keeps models
  loaded through the pauses of normal use.

## Consequences

- The first job after ten idle minutes loads its models again.
- This frees idle memory only. A job that needs more commit than the host has can still exhaust it.
- An outage of ComfyUI restarts the idle period; the service logs the change of state once.

## Verification

- `tests/test_comfyui_idle_release.py`: idle period, activity between polls, outage, ineffective
  release, malformed answers, HTTP shapes, stack placement and the whisper policy.
- After deployment: the service log shows `requesting release` followed by `released`, and
  `torch_vram_total` in `/system_stats` drops.
- Rollback: `docker service scale vision-generation_comfy-idle-release=0`, then revert the change.
