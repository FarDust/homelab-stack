"""The documentation publishes as a Backstage TechDocs site: entry point, catalog entity and links.

Decision record: docs/adr/techdocs_backstage_adr.md
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).parents[1]
DOCS = ROOT / "docs"
PAGES = sorted(DOCS.rglob("*.md"))
LINK = re.compile(r"\]\(<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\)")
FENCE = re.compile(r"^(```|~~~).*?^\1", re.MULTILINE | re.DOTALL)


def _relative_targets(page: Path) -> list[str]:
    text = FENCE.sub("", page.read_text(encoding="utf-8"))
    text = re.sub(r"`[^`\n]*`", "", text)
    targets = [match.group(1) for match in LINK.finditer(text)]
    return [t.split("#", 1)[0] for t in targets if not re.match(r"[a-z][a-z0-9+.-]*:|#", t)]


def test_the_catalog_entity_points_techdocs_at_this_repository() -> None:
    entity = yaml.safe_load((ROOT / "catalog-info.yaml").read_text(encoding="utf-8"))
    assert entity["apiVersion"] == "backstage.io/v1alpha1" and entity["kind"] == "Component"
    assert re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", entity["metadata"]["name"])
    assert entity["metadata"]["annotations"]["backstage.io/techdocs-ref"] == "dir:."
    assert {"type", "lifecycle", "owner"} <= entity["spec"].keys()


def test_mkdocs_uses_the_techdocs_plugin_and_one_entry_point() -> None:
    config = yaml.safe_load((ROOT / "mkdocs.yml").read_text(encoding="utf-8"))
    assert config["docs_dir"] == "docs" and "techdocs-core" in config["plugins"]
    assert (DOCS / "index.md").is_file()
    assert not (DOCS / "README.md").exists()  # MkDocs would have two pages for the site root


@pytest.mark.parametrize("page", PAGES, ids=lambda p: p.relative_to(DOCS).as_posix())
def test_relative_links_resolve_inside_the_published_site(page: Path) -> None:
    bad = []
    for target in _relative_targets(page):
        path = (page.parent / target).resolve()
        if not path.is_file() or DOCS.resolve() not in path.parents:
            bad.append(target)
    assert bad == [], f"use an existing file below docs/ or its GitHub URL: {bad}"


def test_the_index_lists_every_decision_record() -> None:
    linked = set(_relative_targets(DOCS / "index.md"))
    missing = [p.name for p in sorted((DOCS / "adr").glob("*.md")) if f"adr/{p.name}" not in linked]
    assert missing == []
