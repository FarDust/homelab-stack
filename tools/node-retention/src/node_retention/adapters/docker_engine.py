"""Read scoped BuildKit disk usage from the local Docker Engine API."""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Annotated

import httpx
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr, ValidationError

from node_retention.domain.errors import BuildCacheLookupError

_API_VERSION = re.compile(r"([0-9]+)\.([0-9]+)")
_FILTERED_API = (1, 42)
_SUMMARY_API = (1, 52)
_SUPPORTED_API = (1, 56)
NonnegativeBytes = Annotated[int, Field(strict=True, ge=0)]


class _EngineResponse(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)


class _EngineVersion(_EngineResponse):
    ApiVersion: StrictStr
    MinAPIVersion: StrictStr


class _CacheRecord(_EngineResponse):
    Size: NonnegativeBytes
    InUse: StrictBool
    Shared: StrictBool


class _LegacyUsage(_EngineResponse):
    # Older daemon versions serialize the empty cache slice as null.
    BuildCache: list[_CacheRecord] | None


class _CacheSummary(_EngineResponse):
    Reclaimable: NonnegativeBytes = 0  # the daemon leaves the field out when it is zero


class _SummaryUsage(_EngineResponse):
    BuildCacheUsage: _CacheSummary


def _api_version(value: str) -> tuple[int, int]:
    match = _API_VERSION.fullmatch(value)
    if match is None:
        raise BuildCacheLookupError("Docker Engine returned an invalid API version")
    return int(match[1]), int(match[2])


def _request_version(version: _EngineVersion, requested: str | None) -> tuple[int, int]:
    minimum = max(_FILTERED_API, _api_version(version.MinAPIVersion))
    maximum = min(_SUPPORTED_API, _api_version(version.ApiVersion))
    selected = _api_version(requested) if requested is not None else maximum
    if not minimum <= selected <= maximum:
        raise BuildCacheLookupError("Docker Engine API version does not support this scoped build-cache query")
    return selected


def _socket_path(endpoint: str) -> str:
    if not endpoint.startswith("unix:///"):
        raise BuildCacheLookupError("the node-local build-cache query requires a Unix socket Docker context")
    return endpoint.removeprefix("unix://")


class DockerEngineBuildCache:
    """Use the same daemon chosen by the CLI, without scanning unrelated resources.

    `GET /system/df?type=build-cache` is available since API 1.42. API 1.52
    introduced the server's aggregate Reclaimable field. The older CLI sums only
    records that are unused and unshared (see docs/adr/node_disk_retention_adr.md).
    """

    def __init__(self, transport_factory: Callable[[str], httpx.BaseTransport] | None = None) -> None:
        self._transport_factory = transport_factory or (lambda path: httpx.HTTPTransport(uds=path))

    def read(self, endpoint: str, timeout_s: float, requested_api_version: str | None) -> int:
        path = _socket_path(endpoint)
        try:
            with httpx.Client(
                transport=self._transport_factory(path),
                base_url="http://docker",
                timeout=timeout_s,
                trust_env=False,
            ) as client:
                version_response = client.get("/version")
                version_response.raise_for_status()
                version = _request_version(
                    _EngineVersion.model_validate(version_response.json()), requested_api_version
                )
                usage_response = client.get(f"/v{version[0]}.{version[1]}/system/df", params={"type": "build-cache"})
                usage_response.raise_for_status()
                if version >= _SUMMARY_API:
                    return _SummaryUsage.model_validate(usage_response.json()).BuildCacheUsage.Reclaimable
                records = _LegacyUsage.model_validate(usage_response.json()).BuildCache
                return sum(record.Size for record in records or [] if not record.InUse and not record.Shared)
        except (httpx.HTTPError, ValidationError, ValueError) as exc:
            # Do not echo a daemon response body or a connection endpoint in diagnostics.
            error_kind = type(exc).__name__
        raise BuildCacheLookupError(f"scoped Docker build-cache usage query failed ({error_kind})") from None
