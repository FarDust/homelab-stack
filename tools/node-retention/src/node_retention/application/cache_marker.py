"""Read the canonical cache contract through injected filesystem and ledger ports."""

from node_retention.domain.cache_marker import CacheMarker, parse_cache_marker
from node_retention.domain.errors import IncompleteTreeError
from node_retention.domain.ports import FileSystem


def read_cache_marker(fs: FileSystem, path: str) -> CacheMarker | None:
    try:
        text = fs.read_cache_record(f"{path}/.agent-cache")
        return None if text is None else parse_cache_marker(text)
    except (OSError, ValueError) as exc:
        raise IncompleteTreeError(f"cache marker cannot be verified: {path}") from exc
