"""Anchor one proc task directory while reading it; release its descriptor on every path."""

import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from node_retention.domain.handles import ThreadIdentity


@contextmanager
def thread_directory(thread: ThreadIdentity) -> Iterator[Path]:
    path = Path(f"/proc/{thread.pid}/task/{thread.tid}")
    fd = os.open(path, os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        if os.fstat(fd).st_ino != thread.proc_inode:
            raise ValueError("proc thread directory identity changed")
        # The proc magic link refers to the held directory, not a recycled numeric task path.
        yield Path(f"/proc/self/fd/{fd}")
    finally:
        os.close(fd)
