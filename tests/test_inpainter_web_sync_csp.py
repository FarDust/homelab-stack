"""Contract for the Inpainter Web sync origin in the container CSP."""

from pathlib import Path

import yaml

STACK = Path(__file__).parents[1] / "stacks/apps/inpainter-web.yml"


def test_web_stack_renders_the_sync_host_into_the_image_headers_template():
    stack = yaml.safe_load(STACK.read_text(encoding="utf-8"))
    service = stack["services"]["web"]
    assert service["image"] == "${INPAINTER_WEB_IMAGE?err}"
    assert service["environment"]["IL_SYNC_ORIGIN"] == "https://inpainter-data.${LOCAL_DOMAIN:?LOCAL_DOMAIN is required}"
    assert service["configs"] == [
        {"source": "inpainter_web_headers", "target": "/etc/il/headers.conf.template"}
    ]
    config = stack["configs"]["inpainter_web_headers"]
    assert config["name"] == "inpainter_web_headers-v1-${CONFIG_VERSION:-0}"
    assert config["template_driver"] == "golang"

    headers = (STACK.parent / config["file"]).read_text(encoding="utf-8")
    csp = [line for line in headers.splitlines() if line.startswith("add_header Content-Security-Policy ")]
    assert len(csp) == 1
    policy = csp[0].split('"', 1)[1].rsplit('"', 1)[0]
    sync_placeholder = '{{ env "IL_SYNC_ORIGIN" }}'
    assert policy.count(sync_placeholder) == 1
    policy = policy.replace(sync_placeholder, "https://inpainter-data.example.test")
    directives = {}
    for directive in policy.split(";"):
        if directive.strip():
            name, *sources = directive.split()
            directives[name] = sources
    assert directives["connect-src"] == [
        "'self'",
        "blob:",
        "data:",
        "${IL_COMFY_ORIGIN}",
        "${IL_REVIEW_ORIGIN}",
        "${IL_FLAGS_ORIGIN}",
        "${IL_ISSUER_ORIGIN}",
        "https://inpainter-data.example.test",
    ]
    assert directives["default-src"] == ["'none'"]
    assert directives["frame-ancestors"] == ["'none'"]
