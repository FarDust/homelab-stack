"""SHA-256 of a small file, read so that the check does not count as a use of the file."""

from __future__ import annotations

import hashlib
import os


def content_sha256(path: str) -> str | None:
    """None when the file cannot be read without changing its access time (another owner) or cannot be read at all."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOATIME | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest()
    except OSError:
        return None
