"""Contract for the Inpainter Web sync origin in the container CSP."""

from pathlib import Path
from shlex import split

import yaml

STACK = Path(__file__).parents[1] / "stacks/apps/inpainter-web.yml"
HEADERS_TEMPLATE = "./configs/inpainter-web/headers.conf.template"


def test_web_stack_renders_the_sync_host_into_the_image_headers_template():
    stack = yaml.safe_load(STACK.read_text(encoding="utf-8"))
    service = stack["services"]["web"]
    assert service["image"] == "${INPAINTER_WEB_IMAGE?err}"
    assert service["environment"]["IL_SYNC_ORIGIN"] == "https://inpainter-data.${LOCAL_DOMAIN:?LOCAL_DOMAIN is required}"
    assert service["configs"] == [
        {"source": "inpainter_web_headers", "target": "/etc/il/headers.conf.template"}
    ]
    assert stack["configs"]["inpainter_web_headers"] == {
        "file": HEADERS_TEMPLATE,
        "name": "inpainter_web_headers-v1-${CONFIG_VERSION:-0}",
        "template_driver": "golang",
    }


def test_headers_match_the_released_web_policy_except_for_the_exact_sync_origin():
    headers = (STACK.parent / HEADERS_TEMPLATE).read_text(encoding="utf-8")
    data_origin = "https://inpainter-data.example.test"
    sync_placeholder = '{{ env "IL_SYNC_ORIGIN" }}'
    assert headers.count(sync_placeholder) == 1
    rendered = headers.replace(sync_placeholder, data_origin)

    values = {}
    for line in rendered.splitlines():
        if line and not line.startswith("#"):
            command, name, value, modifier = split(line.removesuffix(";"))
            assert command == "add_header" and modifier == "always"
            assert name not in values
            values[name] = value

    policy = values.pop("Content-Security-Policy")
    assert values == {
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
        "X-Frame-Options": "DENY",
        "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
        "Cross-Origin-Opener-Policy": "same-origin",
    }

    directives = {}
    for directive in policy.split(";"):
        name, *sources = directive.split()
        assert name not in directives
        directives[name] = sources
    assert directives == {
        "default-src": ["'none'"],
        "script-src": ["'self'", "'wasm-unsafe-eval'"],
        "style-src": ["'self'", "'unsafe-inline'"],
        "img-src": ["'self'", "data:", "blob:"],
        "font-src": ["'self'", "data:"],
        "connect-src": [
            "'self'",
            "blob:",
            "data:",
            "${IL_COMFY_ORIGIN}",
            "${IL_REVIEW_ORIGIN}",
            "${IL_FLAGS_ORIGIN}",
            "${IL_ISSUER_ORIGIN}",
            data_origin,
        ],
        "manifest-src": ["'self'"],
        "worker-src": ["'self'", "blob:"],
        "base-uri": ["'self'"],
        "form-action": ["'self'"],
        "frame-ancestors": ["'none'"],
    }
