"""What no rule may ever remove, whatever the settings say.

Decision record: docs/adr/node_disk_retention_adr.md, "Protected data and removal records (0.25.0)".
"""

from __future__ import annotations

import re
from fnmatch import fnmatch
from itertools import pairwise

from node_retention.domain.rules import overlaps

# Media library, Docker data (volumes included), game server data (under /var/lib) and system trees.
PROTECTED_ROOTS = (
    "/bin", "/boot", "/etc", "/lib", "/lib64", "/proc", "/sbin", "/sys", "/usr", "/var/lib", "/run",
    "/srv/docker", "/srv/docker-data", "/srv/media",
)

MIB = 1024**2
_LARGE = 10 * MIB
NAME_ONLY = 1024  # size to pass when it is unknown: only names that always mean weights then count

# Default model folders of the common tools, as consecutive path components in lower case.
_MODEL_FOLDERS = (
    *(
        (".cache", name)
        for name in (
            "huggingface", "torch", "whisper", "faster-whisper", "clip", "open_clip", "vllm", "llama.cpp", "modelscope",
            "ollama", "comfyui", "sentence-transformers", "sentence_transformers", "diffusers", "lm-studio", "kagglehub",
            "gpt4all",
        )
    ),
    (".ollama", "models"), (".lmstudio",), (".u2net",), (".insightface",), (".easyocr",), (".keras", "models"),
    ("fastembed_cache",), ("speech-models",),
)
_HUB_FOLDER = re.compile(r"models--.+")

_WEIGHTS = (
    "*.safetensors", "*.sft", "*.gguf", "*.ggml", "*.ckpt", "*.pt", "*.pt2", "*.pth", "*.onnx", "*.onnx_data", "*.tflite",
    "*.keras", "*.nemo", "*.llamafile", "pytorch_model*.bin", "adapter_model*.bin", "diffusion_pytorch_model*.bin",
    "pytorch_lora_weights*.bin", "learned_embeds*.bin", "ggml-*.bin",
)
_WEIGHTS_WHEN_LARGE = ("*.bin", "*.h5", "*.hdf5", "*.pb", "*.pkl", "*.npz", "*.msgpack")
_BLOB = re.compile(r"(sha256-)?[0-9a-f]{40,64}")
# Packages ship small weights and `.pth` path files that the next install brings back.
_PACKAGE_FOLDERS = frozenset(
    {"uv", "uv-cache", ".npm", "npm-cache", "_cacache", "go", "go-build", "site-packages", "node_modules", ".venv", "pip"}
)
_WORLDS_AND_SAVES = ("level.dat", "*.mca", "*.ess", "sav.dat", "*.sav")


def protected_root(path: str, extra: tuple[str, ...] = ()) -> str | None:
    """The protected root that `path` equals, lies in or contains, or None."""
    return next((root for root in (*PROTECTED_ROOTS, *extra) if overlaps(path, root)), None)


def model_folder(path: str) -> str | None:
    """The model folder that `path` is or lies in, or None. Upper and lower case count as the same."""
    parts = path.split("/")
    lowered = [part.lower() for part in parts]
    for start, name in enumerate(lowered):
        for folder in _MODEL_FOLDERS:
            if tuple(lowered[start : start + len(folder)]) == folder:
                return "/".join(parts[: start + len(folder)])
        if _HUB_FOLDER.fullmatch(name):
            return "/".join(parts[: start + 1])
    return None


def protected_file(path: str, size_bytes: int) -> str | None:
    """Why this regular file keeps the tree that holds it: model weights, a game world or a save."""
    *folders, name = path.lower().split("/")
    if any(fnmatch(name, glob) for glob in _WORLDS_AND_SAVES):
        return "game world or save"
    large = size_bytes >= _LARGE
    if any(fnmatch(name, glob) for glob in _WEIGHTS):
        if large or not (_PACKAGE_FOLDERS.intersection(folders) or (name.endswith((".pt", ".pth")) and size_bytes < 1024)):
            return "model weights"
        return None
    if not large:
        return None
    if any(fnmatch(name, glob) for glob in _WEIGHTS_WHEN_LARGE):
        return "model weights"
    if folders and folders[-1] == "blobs" and _BLOB.fullmatch(name):
        return "model weights"
    # A checkout of ComfyUI has this folder with only small placeholders; a large file there is somebody's model.
    if any(a.startswith("comfyui") and b == "models" for a, b in pairwise(folders)):
        return "model weights"
    return None


def protected_entry(path: str, *, is_dir: bool, size_bytes: int) -> str | None:
    """Reason that names the entry, for the tree walk and for the rules that remove single files."""
    if is_dir:
        return f"model folder {path!a}" if model_folder(path) == path else None
    found = protected_file(path, size_bytes)
    return None if found is None else f"{found} {path!a}"
