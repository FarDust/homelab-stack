"""Why a run kept what it kept, in a form short enough for every timer run's journal.

Decision record: docs/adr/node_disk_retention_adr.md, section "Idle time ignores the collector's own reads". A run that
reported only "78 skipped" hid that every idle tree was kept as "used recently" by the collector's own reads.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from node_retention.domain.models import Skipped

_NUMBER = re.compile(r"\d+(?:\.\d+)?")
_PATH = re.compile(r"'[^']*'|/[^\s:,;)]+")


def reason_class(reason: str) -> str:
    """The reason with its numbers and paths replaced, so the same rule groups together."""
    return _NUMBER.sub("N", _PATH.sub("<path>", reason))


def summarize(skipped: Iterable[Skipped], limit: int = 10) -> list[tuple[int, int, str, str]]:
    """(count, bytes, reason class, one example path) per reason class, most frequent first."""
    groups: dict[str, tuple[int, int, str]] = {}
    for item in skipped:
        key = reason_class(item.reason)
        count, size, example = groups.get(key, (0, 0, item.path))
        groups[key] = (count + 1, size + item.size_bytes, example)
    ordered = sorted(groups.items(), key=lambda kv: (-kv[1][0], kv[0]))
    return [(count, size, key, example) for key, (count, size, example) in ordered[:limit]]
