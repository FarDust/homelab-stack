# ComfyUI upload durability

## Context

An accepted image-edit job was interrupted when its GPU worker was replaced. The uploaded file survived only in the stopped task's writable filesystem, while the replacement task had an empty input directory. This makes the same input reference unusable without recovery and defeats a single-upload editing workflow. The user, output, custom node and model directories already have separate storage mounts.

## Decision

Attach a dedicated read/write Docker local named volume to the native image input directory. The GPU host uses a durable Docker data root that is reattached after guest recovery. The existing service is a single replica on an eligible high-end GPU node, and already uses the same local-volume driver for its optional model store. The dedicated input volume keeps raw uploads within the host's existing storage boundary and separate from the shared output and model stores. No image data is transferred by this source change.

Retain the native ComfyUI input naming and queue behavior. A task replacement on the same GPU node can resolve files from the same mounted volume. This change does not make in-flight execution durable or guarantee availability if Swarm schedules the task on a different node or the durable root is lost. The app's recovery path must still detect an absent native history entry and use its existing input reference when available.

Use the configured private storage trust boundary. Before rollout, verify local Docker data-root permissions, disk capacity and retention ownership for raw uploads, including the supported private-mode flow. The stored file must not gain a public object URL or a broader role. Keep source images and deployment identifiers out of this public repository.

## Alternatives

A task-local directory was demonstrably lost on replacement. A node-specific absolute bind path would tie the generic stack to a deployment directory. A separate rclone volume offers cross-node availability but would change the data residency of all raw/private inputs, introduce object-store operation and transfer costs, and leave write-back durability questions. Revisit that alternative only with a documented storage and privacy decision. The existing shared model hierarchy has different cache and access semantics; using it for raw uploads would conflate model and input data.

## Consequences and verification

The volume uses durable node-local disk space outside the rclone cache. Check capacity and the existing node-retention policy before adding data. Retain live job inputs and owner-held recovery files. Confirm durable reads using a disposable synthetic upload before declaring the rollout verified.

Coordinate the canonical service rollout with the owner and a naturally empty native queue. Retain existing stopped tasks containing uploads until the owner has recovered and verified the intended files. Existing private uploads require owner-verified, collision-safe migration; a new empty mount cannot recover old task-layer files on its own.

Verify the rendered mount and unchanged service placement, model roots, access and queue configuration. Confirm an authenticated upload of a disposable fixture, its SHA-256 in the new local volume, and that the same reference and hash resolve after a controlled task replacement on the same node. Confirm the mounted root after an independently scheduled guest recovery if claiming resilience across that event. Check the native private-mode access behavior and preserve the established output/model/LoRA inventories.

Rollback restores the previous service definition through the canonical service deployment workflow. Keep the volume and its recovered inputs available; do not delete them during rollback. Source validation lives in `tests/test_comfyui_input_durability.py` and the existing cache budget tests. Runtime validation remains an owner-controlled rollout step.
