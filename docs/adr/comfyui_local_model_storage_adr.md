# ComfyUI local checkpoint storage

## Context

The shared model hierarchy is backed by an rclone volume. A derived model already held on a GPU-capable node can otherwise incur unnecessary cloud transfer and compete with the shared model cache. Some model variants need qualification against the active native ComfyUI loader before they are suitable for normal application use.

## Decision

Attach an optional Docker local named volume read-only to the existing ComfyUI service. Register only its `checkpoints` subdirectory through an additional Swarm-managed extra-model-paths configuration. ComfyUI loads its image-provided configuration before the additional file; the new root does not set `is_default`. The normal shared model hierarchy, LoRAs, input/output, queue, placement, image and access routes keep their existing contracts. The local volume may be empty and never acts as an authoritative replacement for the shared source.

The operator populates the named volume only after verifying the intended node, durable disk capacity and exact artifact provenance, size and SHA-256. Use unique checkpoint filenames to avoid shadowing existing paths. Store the private source, conversion evidence and node-specific details in the operational ledger; do not include model payloads, deployment identifiers or private routes in source. If source and destination share a filesystem, a hardlink avoids a second copy; otherwise use an exclusive verified staging file. Keep the checkpoint read-only inside the service. Keep original artifacts and data available for rollback.

A deployment to another eligible GPU node can have an empty local volume, where shared checkpoints remain usable. Local files require explicit verification on the actual scheduled node. Selection is available through the existing checkpoint loader and model gallery after their discovery refresh.

## Alternatives

A second cloud model root adds storage operations and transfer for node-local experimental artifacts. Mounting a host-specific absolute source into the public stack reduces portability and can fail on reschedule. Copying into a container writable layer loses persistence on replacement. The local named volume uses existing Docker storage management and avoids these drawbacks.

## Consequences and verification

The new volume and config require a normal service task replacement. The operator coordinates the replacement with the service owner and confirms the normal queue contains no active user jobs at maintenance time. No new external queue authority is introduced. Verify the rendered config, unchanged network/placement/shared mounts, healthy task, and exact local checkpoint in the native loader and gallery. Confirm the original checkpoints and LoRAs still appear. An actual application-generated result and measured device/host memory are separate acceptance evidence for a derived model.

Rollback restores the previous service definition through the canonical deployment workflow. The local volume and already verified data remain intact for later reuse. Tests in `tests/test_comfyui_local_model_storage.py` verify the source wiring, optional local-volume definition, distinct search roots, preserved queue-facing configuration and placement.
