"""Contract of the openGym stack: one writer, closed sign-up, private route, copies that cannot be deleted.

Decision record: docs/adr/opengym_stack_adr.md
"""

import json
import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).parents[1]
STACK = yaml.safe_load((ROOT / "stacks/apps/opengym.yml").read_text(encoding="utf-8"))
API = STACK["services"]["opengym-api"]
WEB = STACK["services"]["web"]
KEEPER = ROOT / "tools/opengym-keeper"
MEASURED_STALL_S = 165  # docs/adr/health_check_tolerance_adr.md


def _seconds(value: str) -> int:
    return int(value.removesuffix("s"))


def _labels() -> dict[str, str]:
    return dict(label.split("=", 1) for label in WEB["deploy"]["labels"])


def test_there_is_never_a_second_writer() -> None:
    deploy = API["deploy"]
    assert deploy["replicas"] == 1 and deploy["update_config"]["order"] == "stop-first"
    # An automatic rollback would open newer data with an older version.
    assert deploy["update_config"]["failure_action"] == "pause"
    assert deploy["restart_policy"] == {"condition": "any", "delay": "30s"}


@pytest.mark.parametrize("service", [API, WEB], ids=["api", "web"])
def test_runtime_is_hardened_and_bounded(service: dict) -> None:
    assert service["cap_drop"] == ["ALL"] and service["security_opt"] == ["no-new-privileges:true"]
    assert "ports" not in service
    assert service["deploy"]["resources"]["limits"]["memory"]
    assert "node.labels.node.ephemeral != true" in service["deploy"]["placement"]["constraints"]
    assert _seconds(service["healthcheck"]["interval"]) * service["healthcheck"]["retries"] > MEASURED_STALL_S


def test_only_the_api_has_a_read_only_filesystem() -> None:
    """Swarm mounts a tmpfs as root and drops its mode, so nginx (uid 101) could not write its configuration."""
    assert API["read_only"] is True
    assert "read_only" not in WEB and [v["target"] for v in WEB["volumes"]] == ["/tmp"]


def test_the_stop_leaves_time_for_the_last_copy() -> None:
    source = (KEEPER / "src/application/supervisor.rs").read_text(encoding="utf-8")
    limits = dict(re.findall(r"const (\w+): Duration = Duration::from_secs\((\d+)\)", source))
    needed = int(limits["APP_STOP_GRACE"]) + int(limits["FINAL_COPY_LIMIT"])
    assert _seconds(API["stop_grace_period"]) > needed


def test_copies_are_more_frequent_than_the_required_15_minutes() -> None:
    env = API["environment"]
    assert int(env["KEEPER_MAX_INTERVAL_SECONDS"]) <= 600 and int(env["KEEPER_DEBOUNCE_SECONDS"]) <= 60


def test_only_the_web_service_has_a_route_and_it_starts_closed() -> None:
    assert "labels" not in API["deploy"] and "traefik-public" not in API["networks"]
    labels = _labels()
    assert labels["traefik.enable"] == "${OPENGYM_ROUTE_ENABLED:-false}"
    assert labels["traefik.http.routers.opengym.rule"] == "Host(`opengym.${LOCAL_DOMAIN?err}`)"
    assert WEB["environment"]["BACKEND"] == "opengym-api"


def test_sign_in_is_keycloak_only() -> None:
    env = API["environment"]
    assert (env["OIDC_ONLY"], env["INVITE_ONLY"], env["ALLOW_GUEST"]) == ("1", "1", "0")
    assert env["OIDC_ROLE_MAP"] == "access=opengym,admin=opengym-admin"
    for name in ("FIRST_USER_ADMIN", "PASSWORD_LOGIN", "OIDC_EMAIL_LINKING", "OIDC_CLIENT_SECRET"):
        assert name not in env
    assert env["ORIGIN"] == f"https://{env['RP_ID']}"


def test_no_ai_and_no_outside_provider() -> None:
    env = API["environment"]
    assert env["COACH_DISABLED"] == "1" and env["API_TOKENS"] == "off"
    assert not {"INTEGRATIONS", "LIBRARY", "TRAINERS", "MCP"} & env.keys()


def test_images_are_pinned_and_both_parts_have_the_same_version() -> None:
    dockerfile = (KEEPER / "Dockerfile").read_text(encoding="utf-8")
    bases = re.findall(r"^FROM (\S+)", dockerfile, re.M)
    assert len(bases) == 3 and all(re.search(r":[\w.-]+@sha256:[0-9a-f]{64}$", b) for b in bases)
    api = next(b for b in bases if "opengym-api:" in b).split(":")[1].split("@")[0]
    web = WEB["image"].split(":")[1].split("@")[0]
    assert api == web and "@sha256:" in WEB["image"]


def test_the_backup_key_can_delete_nothing_but_locks() -> None:
    policy = json.loads((ROOT / "tools/opengym-ops/src/opengym_ops/assets/policy.json").read_text(encoding="utf-8"))
    actions = {a for s in policy["Statement"] for a in s["Action"]}
    assert not any("*" in a or a.startswith("s3:PutBucket") for a in actions)
    deletes = [s["Resource"] for s in policy["Statement"] if any("Delete" in a for a in s["Action"])]
    assert deletes == [["arn:aws:s3:::@BUCKET@/live/locks/*"]]


def test_the_store_is_part_of_the_off_site_backup() -> None:
    backup = (ROOT / "stacks/main/backup.yml").read_text(encoding="utf-8")
    assert "main-rustfs_rustfs_data:/source/main-rustfs_rustfs_data:ro" in backup


def test_every_alert_uses_a_metric_the_keeper_exports() -> None:
    exported = set(re.findall(r'^\s+\("(\w+)", "', (KEEPER / "src/domain/metrics.rs").read_text(encoding="utf-8"), re.M))
    exported |= set(re.findall(r'^\s+"(\w+)",$', (KEEPER / "src/domain/metrics.rs").read_text(encoding="utf-8"), re.M))
    rules = (ROOT / "stacks/main/configs/prometheus/alert.rules").read_text(encoding="utf-8")
    used = set(re.findall(r"opengym_keeper_(\w+)\{", rules))
    assert used and used <= exported


def test_no_source_file_exceeds_the_module_ceiling() -> None:
    files = [*KEEPER.glob("src/**/*.rs"), *(ROOT / "tools/opengym-ops").glob("[st]*/**/*.py")]
    assert files and max(len(f.read_text(encoding="utf-8").splitlines()) for f in files) <= 1000


def test_the_runbook_deploys_no_stack_but_its_own() -> None:
    """CONFIG_VERSION is part of the config names, so a full deploy of a shared stack replaces unrelated services."""
    text = (ROOT / "docs/runbooks/opengym.md").read_text(encoding="utf-8")
    assert set(re.findall(r"deploy stack ([\w-]+)", text)) == {"apps-opengym"}
    assert set(re.findall(r"deploy service ([\w-]+) --bump-config", text)) == {"prometheus", "gatus"}
