"""Owner-publication stack remains dark with exact CORS origins."""

from pathlib import Path

import yaml

ROOT = Path(__file__).parents[1]


def test_owner_publication_defaults_to_dark_without_approved_client_ids():
    stack = yaml.safe_load((ROOT / "stacks/apps/image-review.yml").read_text(encoding="utf-8"))
    environment = stack["services"]["api"]["environment"]
    assert environment["IMAGE_REVIEW_OWNER_PUBLICATION_ENABLED"] == "${IMAGE_REVIEW_OWNER_PUBLICATION_ENABLED:-false}"
    assert environment["IMAGE_REVIEW_OWNER_PUBLICATION_ISSUER"] == "https://idp.${LOCAL_DOMAIN?err}/realms/sigilcore"
    assert environment["IMAGE_REVIEW_OWNER_PUBLICATION_CLIENTS"] == "${IMAGE_REVIEW_OWNER_PUBLICATION_CLIENTS:-[]}"
    assert "IMAGE_REVIEW_OWNER_PUBLICATION_ROLE" not in environment


def test_browser_cors_uses_only_existing_private_web_origins():
    stack = yaml.safe_load((ROOT / "stacks/apps/image-review.yml").read_text(encoding="utf-8"))
    labels = dict(label.split("=", 1) for label in stack["services"]["api"]["deploy"]["labels"])
    prefix = "traefik.http.middlewares.image-review-cors.headers."
    expected = set()
    for filename in ("image-review-web.yml", "inpainter-web.yml"):
        web = yaml.safe_load((ROOT / "stacks/apps" / filename).read_text(encoding="utf-8"))["services"]["web"]
        rules = [label for label in web["deploy"]["labels"] if ".rule=Host(`" in label]
        assert len(rules) == 1
        expected.add("https://" + rules[0].split("Host(`", 1)[1].removesuffix("`)"))
    assert set(labels[prefix + "accesscontrolalloworiginlist"].split(",")) == expected
    assert len(expected) == 2
    assert labels[prefix + "accesscontrolallowmethods"] == "GET,POST,PUT,DELETE,OPTIONS"
    assert labels[prefix + "accesscontrolallowheaders"] == "authorization,content-type,x-sha256,if-none-match"
