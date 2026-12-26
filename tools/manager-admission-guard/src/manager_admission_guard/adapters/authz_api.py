"""Docker authorization plugin protocol (Plugin.Activate, AuthZReq, AuthZRes) over ASGI.

Protocol: https://docs.docker.com/engine/extend/plugins_authorization/
Decision: docs/adr/manager_build_refusal_adr.md.
"""

import base64
import binascii
from collections.abc import Callable

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from manager_admission_guard.domain.build_policy import (
    BuildDecision,
    BuildPolicy,
    EngineRequest,
    MalformedRequest,
    decide_build,
)

PLUGIN_CONTENT_TYPE = "application/vnd.docker.plugins.v1+json"


class AuthzRequest(BaseModel):
    """The fields this plugin reads; the Engine always sends method and URI.

    Wire names follow the Engine's Go struct tags (moby pkg/authorization/api.go), not the field names in the
    documentation: the URI travels as `RequestUri`.
    """

    model_config = ConfigDict(extra="ignore", populate_by_name=False)
    method: str = Field(alias="RequestMethod")
    uri: str = Field(alias="RequestUri")
    body: str | None = Field(default=None, alias="RequestBody")  # base64 of the raw body; absent for empty bodies


def _plugin_response(payload: dict[str, object]) -> JSONResponse:
    return JSONResponse(payload, media_type=PLUGIN_CONTENT_TYPE)


def _decode_body(encoded: str | None) -> bytes | None:
    """The Engine encodes the raw body ([]byte) as base64; it sends none for empty or non-JSON bodies."""
    if not encoded:
        return None
    try:
        return base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as exc:  # ValueError: non-ASCII characters
        raise MalformedRequest(f"request body is not base64 ({exc.__class__.__name__})") from exc


def create_app(policy: BuildPolicy, record: Callable[[dict[str, object]], None]) -> Starlette:
    """Build the plugin app. `record` receives one dict per refusal or protocol error."""

    async def activate(_: Request) -> JSONResponse:
        return _plugin_response({"Implements": ["authz"]})

    async def authz_request(request: Request) -> JSONResponse:
        try:
            parsed = AuthzRequest.model_validate_json(await request.body())
            engine_request = EngineRequest(parsed.method, parsed.uri, _decode_body(parsed.body))
            decision: BuildDecision = decide_build(policy, engine_request)
        except (ValidationError, MalformedRequest) as exc:
            # An unreadable request is an explicit error: the Engine denies it and shows Err.
            error = f"manager build refusal plugin could not read the request: {exc.__class__.__name__}"
            # Record field locations only: request bodies can carry container environment values.
            detail = (
                [".".join(map(str, item["loc"])) for item in exc.errors()]
                if isinstance(exc, ValidationError)
                else str(exc)
            )
            record({"event": "error", "error": exc.__class__.__name__, "detail": detail})
            return _plugin_response({"Allow": False, "Err": error})
        if decision.allow:
            return _plugin_response({"Allow": True})
        record({"event": "refuse", "method": parsed.method, "uri": parsed.uri.split("?", 1)[0]})
        return _plugin_response({"Allow": False, "Msg": decision.message})

    async def authz_response(_: Request) -> JSONResponse:
        # Every refusal happens before the Engine acts; responses pass unchanged.
        return _plugin_response({"Allow": True})

    async def unexpected(_: Request, exc: Exception) -> JSONResponse:
        # Any other failure is recorded and denies the request explicitly.
        record({"event": "error", "error": exc.__class__.__name__})
        error = f"manager build refusal plugin failed: {exc.__class__.__name__}"
        return _plugin_response({"Allow": False, "Err": error})

    return Starlette(
        exception_handlers={Exception: unexpected},
        routes=[
            Route("/Plugin.Activate", activate, methods=["POST"]),
            Route("/AuthZPlugin.AuthZReq", authz_request, methods=["POST"]),
            Route("/AuthZPlugin.AuthZRes", authz_response, methods=["POST"]),
        ],
    )
