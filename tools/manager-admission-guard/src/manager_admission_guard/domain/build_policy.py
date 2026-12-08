"""Pure rules that refuse image builds on the Swarm manager at the Engine API.

Rationale and the list of refused endpoints: docs/adr/manager_build_refusal_adr.md.
"""

import json
import re
from dataclasses import dataclass
from urllib.parse import parse_qs, unquote, urlsplit

# Optional API version prefix, as in /v1.56/build; the Engine router accepts any /v[0-9.]+.
_VERSION = r"(?:/v[0-9.]+)?"
# Classic builds (/build) and BuildKit through the Engine (/session for the client session,
# /grpc for the build controller). /build/prune and /build/cancel stay allowed.
_BUILD_ENDPOINTS = re.compile(rf"^{_VERSION}/(?:build|session|grpc)$")
_CONTAINER_CREATE = re.compile(rf"^{_VERSION}/containers/create$")
# buildx docker-container builders: create, start and the exec that carries the BuildKit connection.
_CONTAINER_ACTION = re.compile(rf"^{_VERSION}/containers/(?P<ref>[^/]+)/(?:start|exec)$")
BUILDX_CONTAINER_PREFIX = "buildx_buildkit_"


class MalformedRequest(ValueError):
    """The Engine sent an authorization request this policy cannot read."""


@dataclass(frozen=True)
class EngineRequest:
    method: str
    uri: str
    body: bytes | None  # raw request body; the Engine omits it when empty or not JSON


@dataclass(frozen=True)
class BuildPolicy:
    manager: str
    build_node: str

    def refusal(self, what: str) -> str:
        return (
            f"{what} refused: image builds do not run on the Swarm manager {self.manager}. "
            f"Build on {self.build_node} instead (ssh to {self.build_node}, or set "
            f"DOCKER_HOST=ssh://<user>@{self.build_node}); `cluster-utils deploy build-service` "
            f"uses {self.build_node} by default. Policy: docs/adr/manager_build_refusal_adr.md"
        )


@dataclass(frozen=True)
class BuildDecision:
    allow: bool
    message: str = ""


ALLOW = BuildDecision(allow=True)


def _is_buildkit_image(image: object) -> bool:
    """True for any BuildKit daemon image (moby/buildkit, a mirror of it), whatever its tag or digest."""
    if not isinstance(image, str):
        return False
    repository = image.split("@", 1)[0]
    last = repository.rsplit("/", 1)[-1]
    return last.split(":", 1)[0] == "buildkit"


def _create_image(body: bytes | None) -> object:
    """The Image of a container create body.

    The Engine only accepts JSON creates and forwards JSON bodies up to 4 MiB to the plugin (it rejects larger
    ones itself), so a create without a body is unreadable, not unknown.
    """
    if body is None:
        raise MalformedRequest("container create arrived without its JSON body")
    try:
        parsed = json.loads(body)
    except ValueError as exc:
        raise MalformedRequest(f"container create body is not JSON ({exc})") from exc
    if not isinstance(parsed, dict):
        raise MalformedRequest("container create body is not a JSON object")
    return parsed.get("Image")  # optional in the Engine contract; the Engine rejects a create without it


def decide_build(policy: BuildPolicy, request: EngineRequest) -> BuildDecision:
    """Refuse build endpoints and buildx builder containers; allow every other request."""
    parts = urlsplit(request.uri)
    if not request.method or not request.uri.startswith("/"):
        # Path only: query strings can carry build arguments.
        raise MalformedRequest(f"request method {request.method!r} or path {parts.path!r} is not an Engine request")
    path = unquote(parts.path)
    method = request.method.upper()

    if _BUILD_ENDPOINTS.match(path):
        return BuildDecision(False, policy.refusal(f"{method} {path}"))

    if method == "POST" and _CONTAINER_CREATE.match(path):
        name = parse_qs(parts.query).get("name", [""])[0].lstrip("/")
        if name.startswith(BUILDX_CONTAINER_PREFIX):
            return BuildDecision(False, policy.refusal(f"buildx builder container {name}"))
        image = _create_image(request.body)
        if _is_buildkit_image(image):
            return BuildDecision(False, policy.refusal(f"BuildKit container from image {image}"))
        return ALLOW

    action = _CONTAINER_ACTION.match(path)
    if method == "POST" and action and action.group("ref").lstrip("/").startswith(BUILDX_CONTAINER_PREFIX):
        return BuildDecision(False, policy.refusal(f"buildx builder container {action.group('ref')}"))
    return ALLOW
