"""The weekly restore check must cover every volume that holds irreplaceable data.

Decision record: docs/adr/node_volume_restic_backup_adr.md
"""

from __future__ import annotations

from pathlib import Path

import yaml

STACK = Path(__file__).parents[1] / "stacks/main/backup.yml"
REQUIRED_VERIFY_TAGS = {
    "main-identity_openbao_data",
    "database-dumps",
    "productivity-automations_n8n_data",
    "devtools-ontology_neo4j_ontology_data",
    "main-rustfs_rustfs_data",  # Image Review blobs live in RustFS
}


def verify_tags() -> set[str]:
    stack = yaml.safe_load(STACK.read_text())
    env = stack["services"]["volume-backup"]["environment"]
    (value,) = [e.split("=", 1)[1] for e in env if e.startswith("VB_VERIFY_TAGS=")]
    return set(value.split())


def test_verify_tags_cover_required_volumes() -> None:
    assert REQUIRED_VERIFY_TAGS <= verify_tags()


def test_the_app_repository_is_backed_up_and_content_checked() -> None:
    """Issue 127: the only copy of circle 0 APKs lives in this volume."""
    stack = yaml.safe_load(STACK.read_text())
    service = stack["services"]["volume-backup"]
    assert "VB_FDROID_TAGS=apps-dist_apps_dist_data" in service["environment"]
    assert "apps-dist_apps_dist_data:/source/apps-dist_apps_dist_data:ro" in service["volumes"]
    assert stack["volumes"]["apps-dist_apps_dist_data"] == {"external": True}


def test_every_verify_tag_is_backed_up() -> None:
    stack = yaml.safe_load(STACK.read_text())
    mounts = {
        m.split(":")[0] if isinstance(m, str) else ""
        for m in stack["services"]["volume-backup"]["volumes"]
    }
    volume_tags = {t for t in verify_tags() if t != "database-dumps"}
    assert volume_tags <= mounts
