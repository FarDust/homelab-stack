"""Check native CPU region model custody before starting ComfyUI."""

import os
from pathlib import Path
import stat
import sys


MODEL_ROOT = Path("/stable-diffusion/models")
REQUIRED_MODELS = {
    "checkpoints/sam3.1_multiplex_fp16.safetensors": 1_745_546_848,
    "text_encoders/qwen3.5_08b_bf16_2fc06364.safetensors": 1_746_942_600,
}


def validate_models(root: Path) -> None:
    """Fail explicitly on missing, aliased, or incomplete required assets."""
    for relative, expected_size in REQUIRED_MODELS.items():
        path = root / relative
        if path.resolve() != root.resolve() / relative:
            raise RuntimeError(f"region CPU model path is aliased: {relative}")
        try:
            metadata = path.stat()
        except OSError as error:
            raise RuntimeError(f"region CPU model is unavailable: {relative}") from error
        if not stat.S_ISREG(metadata.st_mode) or not os.access(path, os.R_OK):
            raise RuntimeError(f"region CPU model is not a readable file: {relative}")
        if metadata.st_nlink != 1:
            raise RuntimeError(f"region CPU model is hardlinked: {relative}")
        if metadata.st_size != expected_size:
            raise RuntimeError(
                f"region CPU model size mismatch: {relative}, "
                f"expected {expected_size}, observed {metadata.st_size}"
            )
    for path in root.rglob("*"):
        relative = path.relative_to(root).as_posix()
        if path.is_symlink() or (path.is_file() and relative not in REQUIRED_MODELS):
            raise RuntimeError(f"unexpected object in private CPU model volume: {path.name}")


def main() -> None:
    validate_models(MODEL_ROOT)
    os.execv(sys.executable, [sys.executable, "-u", "main.py", *sys.argv[1:]])


if __name__ == "__main__":
    main()
