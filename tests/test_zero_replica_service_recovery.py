"""Contract tests for services that must refill their slot instead of staying at 0/1.

Decision record: docs/adr/zero_replica_service_recovery_adr.md.
"""

from pathlib import Path

import yaml

ROOT = Path(__file__).parents[1]


def _service(stack: str, name: str) -> dict:
    return yaml.safe_load((ROOT / stack).read_text())["services"][name]


def test_minio_uses_digest_pinned_chainguard_build_as_root() -> None:
    minio = _service("stacks/main/storage.yml", "minio")
    assert minio["image"].startswith("cgr.dev/chainguard/minio:")
    assert "@sha256:" in minio["image"]
    assert "quay.io/minio" not in minio["image"]
    assert minio["user"] == "0:0"


def test_minio_stays_with_its_node_local_volume() -> None:
    constraints = _service("stacks/main/storage.yml", "minio")["deploy"]["placement"]["constraints"]
    assert "node.labels.swarm.leader == true" in constraints


def test_playwright_refills_its_slot_and_keeps_live_shape() -> None:
    svc = _service("stacks/compute/execution.yml", "playwright")
    assert "@sha256:" in svc["image"]
    deploy = svc["deploy"]
    assert deploy["replicas"] == 1
    assert deploy["placement"]["max_replicas_per_node"] == 1
    assert deploy["placement"]["constraints"] == ["node.labels.load.tier != light"]
    policy = deploy["restart_policy"]
    assert policy == {"condition": "any", "delay": "5s", "max_attempts": 10, "window": "300s"}


def test_firefly_upload_backup_refills_its_slot_next_to_firefly() -> None:
    backup = _service("stacks/productivity/finance.yml", "firefly-upload-backup")
    firefly = _service("stacks/productivity/finance.yml", "fireflyiii")
    policy = backup["deploy"]["restart_policy"]
    assert policy == {"condition": "any", "delay": "10s", "max_attempts": 10, "window": "300s"}
    # condition any is only safe while the script stays long-running; BACKUP_ONCE=true would loop backups.
    assert not any("BACKUP_ONCE" in str(e) for e in backup.get("environment", []))
    assert backup["deploy"]["placement"] == firefly["deploy"]["placement"]
    assert "node.labels.storage.manager == true" in backup["deploy"]["placement"]["constraints"]


def test_no_hostname_pins() -> None:
    for stack, name in [
        ("stacks/main/storage.yml", "minio"),
        ("stacks/compute/execution.yml", "playwright"),
        ("stacks/productivity/finance.yml", "firefly-upload-backup"),
    ]:
        constraints = _service(stack, name)["deploy"]["placement"].get("constraints", [])
        assert not any("node.hostname" in c for c in constraints)


def test_japan_trip_backend_refills_its_slot_after_a_clean_exit() -> None:
    """2026-12-02: SIGTERM -> exit 0 under `on-failure` left the service at 0/1 for four hours."""
    backend = _service("stacks/apps/japan-trip-backend.yml", "backend")
    assert backend["deploy"]["restart_policy"] == {"condition": "any", "delay": "5s", "max_attempts": 10, "window": "300s"}
    assert backend["deploy"]["replicas"] == 1
    assert backend["image"] == "${JT_BACKEND_IMAGE?err}"  # the digest-pinned reference comes from the env contract, never a literal tag
    constraints = backend["deploy"]["placement"]["constraints"]
    assert not any("node.hostname" in c for c in constraints)

def test_apps_dist_web_refills_its_slot_after_a_clean_exit() -> None:
    """2026-12-23: a clean exit under `on-failure` left apps-dist_web at 0/1 and the public route at 502."""
    web = _service("stacks/apps/dist.yml", "web")
    deploy = web["deploy"]
    assert deploy["replicas"] == 1
    assert deploy["restart_policy"] == {"condition": "any", "delay": "5s", "max_attempts": 10, "window": "300s"}
    assert "@sha256:" in web["image"]
    assert "node.labels.storage.manager == true" in deploy["placement"]["constraints"]
    assert not any("node.hostname" in c for c in deploy["placement"]["constraints"])


def test_interactive_app_daemons_refill_slots_after_clean_exit() -> None:
    for stack, name, image in (
        ("stacks/apps/decision-inbox.yml", "api", "${DECISION_INBOX_IMAGE?err}"),
        ("stacks/apps/image-review.yml", "api", "${IMAGE_REVIEW_IMAGE?err}"),
        ("stacks/apps/japan-trip-assistant.yml", "assistant", "${JT_ASSISTANT_IMAGE?err}"),
        ("stacks/apps/japan-trip-mcp.yml", "mcp", "${JT_MCP_IMAGE?err}"),
    ):
        service = _service(stack, name)
        deploy = service["deploy"]
        assert service["image"] == image
        assert deploy["replicas"] == 1
        assert deploy["placement"]["constraints"] == [
            "node.labels.load.tier == light",
            "node.labels.node.ephemeral != true",
        ]
        assert deploy["restart_policy"] == {
            "condition": "any",
            "delay": "5s",
            "max_attempts": 10,
            "window": "300s",
        }


def test_gaming_panel_refills_its_slot_after_a_clean_exit() -> None:
    """2026-12-23: a clean exit under `on-failure` left hobby-gaming_panel at 0/1. The old policy had no attempt limit."""
    deploy = _service("stacks/hobby/gaming.yml", "panel")["deploy"]
    policy = deploy["restart_policy"]
    assert deploy["replicas"] == 1
    assert policy["condition"] == "any"
    assert int(policy["delay"].rstrip("s")) * policy["max_attempts"] > int(policy["window"].rstrip("s"))


def test_finance_compass_refills_its_slots_after_a_clean_exit() -> None:
    """2026-12-24: a clean exit under `on-failure` left apps-finance-compass_api at 0/1 for five days."""
    for name, delay in (("api", "35s"), ("sync", "35s")):
        policy = _service("stacks/apps/finance-compass.yml", name)["deploy"]["restart_policy"]
        assert policy == {"condition": "any", "delay": delay, "max_attempts": 10, "window": "300s"}


def test_services_stay_off_the_ephemeral_node() -> None:
    for stack, name in (("stacks/llms/governance.yml", "open-webui"), ("stacks/apps/supabase.yml", "analytics")):
        assert "node.labels.node.ephemeral != true" in _service(stack, name)["deploy"]["placement"]["constraints"]


def test_neo4j_starts_without_the_recursive_chown() -> None:
    neo4j = _service("stacks/devtools/ontology.yml", "neo4j")
    assert neo4j["user"] == "7474:7474"
    assert neo4j["healthcheck"]["start_period"] == "300s"
