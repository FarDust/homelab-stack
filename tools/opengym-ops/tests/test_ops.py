"""The move and the bucket job against a cluster in memory."""

import json
import subprocess
import sys
from contextlib import AbstractContextManager, nullcontext
from pathlib import Path

import pytest

from opengym_ops.adapters.docker_cli import DockerCli
from opengym_ops.application.service import Ops
from opengym_ops.domain.errors import OpsError
from opengym_ops.domain.models import ApiSpec, Job, Node, SecretFile, Task
from opengym_ops.domain.rules import read_variable, require_digest, set_variables, the_node_of
from opengym_ops.settings import Settings


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def unix(self) -> int:
        return int(self.now)

    def elapsed(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def node(name: str, tier: str, *, ready: bool = True) -> Node:
    return Node(name, ready, True, {"load.tier": tier})


class FakeCluster:
    """Two nodes with one volume each and a store, with switches for every failure."""

    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock
        self.variables = {"OPENGYM_LOAD_TIER": "light", "OPENGYM_EPOCH": "1"}
        self.known = [node("a", "light"), node("b", "heavy")]
        self.copies = [self._copy(1, 990, final=False)]
        self.replicas = 1
        self.final_copy = True
        self.restore_fails = False
        self.deployable = True
        self.deploy_fails = False
        self.image = "image@sha256:" + "a" * 64
        self.free = 40
        self.restored_on: list[str] = []
        self.deploys = 0
        self.ghost: Task | None = None
        self.jobs: list[Job] = []
        self.secrets: set[str] = set()

    def _copy(self, epoch: int, unix: int, *, final: bool) -> dict:
        return {
            "id": f"{epoch}-{unix}",
            "unix": unix,
            "epoch": epoch,
            "users": 2,
            "fingerprint": "f",
            "verified": True,
            "is_final": final,
        }

    def spec(self, overrides: dict[str, str]) -> ApiSpec:
        values = {**self.variables, **overrides}
        return ApiSpec(
            image=self.image,
            web_image="web",
            environment={
                "KEEPER_EPOCH": values["OPENGYM_EPOCH"],
                "RESTIC_REPOSITORY": "s3:http://rustfs:9000/opengym-backup/live",
                "OIDC_ISSUER": "private",
            },
            secrets=(SecretFile("s-1", "s3_access_key", "f"), SecretFile("r-1", "restic_password", "f")),
            volume="v",
            tier=values["OPENGYM_LOAD_TIER"],
        )

    def exclusive(self) -> AbstractContextManager[None]:
        return nullcontext()

    def nodes(self) -> list[Node]:
        return self.known

    def tasks(self, service: str) -> list[Task]:
        name = next(n.name for n in self.known if n.labels["load.tier"] == self.variables["OPENGYM_LOAD_TIER"])
        ghosts = [self.ghost] if self.ghost else []
        return ghosts if self.replicas == 0 else [Task("t", name, "running", None), *ghosts]

    def service_exists(self, service: str) -> bool:
        return False

    def scale(self, service: str, replicas: int) -> None:
        self.replicas = replicas
        self.clock.sleep(1)
        if replicas == 0 and self.final_copy:
            self.copies.append(self._copy(int(self.variables["OPENGYM_EPOCH"]), self.clock.unix(), final=True))

    def ensure_secret(self, name: str, file: str) -> None:
        self.secrets.add(name)

    def remove_secret(self, name: str) -> None:
        self.secrets.discard(name)

    def secrets_of(self, service: str) -> dict[str, str]:
        return {"rustfs_access_key": "root-a", "rustfs_secret_key": "root-s"}

    def free_addresses(self, network: str) -> int:
        return self.free

    def run_job(self, job: Job) -> str:
        self.jobs.append(job)
        self.clock.sleep(1)
        if job.image == "web":
            return ""
        if job.entrypoint == "sh":
            return "noise\nPROVED bucket=opengym-backup"
        if job.args == ("report",):
            good = sorted(self.copies, key=lambda c: (c["epoch"], c["unix"]))
            final = [c for c in good if c["is_final"]]
            newest_final = final[-1] if final else None
            return json.dumps({"snapshots": len(good), "newest_verified": good[-1], "newest_final": newest_final})
        if job.args[0] == "restore":
            if self.restore_fails:
                raise OpsError("restored files differ")
            chosen = next(c for c in self.copies if c["id"] == job.args[2])
            self.restored_on.append(job.constraints[0])
            return json.dumps({"restored": chosen, "epoch": int(job.environment["KEEPER_EPOCH"]), "milliseconds": 5})
        return "{}"

    def save_variables(self, values: dict[str, str]) -> None:
        self.variables.update(values)

    def check_deployable(self) -> None:
        if not self.deployable:
            raise OpsError("not the reviewed stack file")

    def deploy(self) -> None:
        if self.deploy_fails:
            raise OpsError("GitHub does not answer")
        self.deploys += 1
        self.replicas = 1
        self.copies.append(self._copy(int(self.variables["OPENGYM_EPOCH"]), self.clock.unix(), final=False))


@pytest.fixture
def cluster() -> FakeCluster:
    return FakeCluster(FakeClock())


def ops(cluster: FakeCluster) -> Ops:
    return Ops(cluster, cluster.clock, Settings(_env_file=None), lambda _: None)


def test_a_move_restores_the_last_copy_and_raises_the_epoch(cluster: FakeCluster) -> None:
    result = ops(cluster).move("heavy")
    assert (result.source, result.target, result.epoch, result.data_age_seconds) == ("a", "b", 2, 0)
    assert result.snapshot == next(c["id"] for c in cluster.copies if c["is_final"])
    assert cluster.restored_on == ["node.labels.load.tier == heavy"]
    assert cluster.variables == {"OPENGYM_LOAD_TIER": "heavy", "OPENGYM_EPOCH": "2"}
    assert (cluster.replicas, cluster.deploys) == (1, 1)
    assert list(result.steps)[-1] == "first copy after the start"


def test_going_back_is_another_move(cluster: FakeCluster) -> None:
    ops(cluster).move("heavy")
    assert ops(cluster).move("light").epoch == 3


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"final_copy": False}, "without a good last copy"),
        ({"restore_fails": True}, "restored files differ"),
    ],
)
def test_a_failed_move_starts_the_old_node_again(cluster: FakeCluster, change: dict, message: str) -> None:
    for name, value in change.items():
        setattr(cluster, name, value)
    with pytest.raises(OpsError, match=message):
        ops(cluster).move("heavy")
    assert cluster.replicas == 1 and cluster.deploys == 0
    assert cluster.variables == {"OPENGYM_LOAD_TIER": "light", "OPENGYM_EPOCH": "1"}


@pytest.mark.parametrize(
    ("change", "tier", "message"),
    [
        ({"free": 3}, "heavy", "only 3 addresses"),
        ({"deployable": False}, "heavy", "not the reviewed stack file"),
        ({"image": "image:1.0"}, "heavy", "has no digest"),
        ({}, "light", "already belongs"),
        ({}, "absent", "exactly one permanent node; it fits: none"),
        ({"known": [node("a", "light"), node("b", "heavy"), node("c", "heavy")]}, "heavy", "b, c"),
        ({"known": [node("a", "light"), node("b", "heavy", ready=False)]}, "heavy", "not ready and active"),
        ({"known": [node("a", "light", ready=False), node("b", "heavy")]}, "heavy", "see --source-is-off"),
    ],
)
def test_a_move_that_cannot_work_stops_nothing(cluster: FakeCluster, change: dict, tier: str, message: str) -> None:
    for name, value in change.items():
        setattr(cluster, name, value)
    with pytest.raises(OpsError, match=message):
        ops(cluster).move(tier)
    assert cluster.replicas == 1 and not cluster.restored_on


def test_late_success_exceeds_deadline(cluster: FakeCluster) -> None:
    def slow_success() -> bool:
        cluster.clock.sleep(3)
        return True

    with pytest.raises(OpsError, match="late"):
        ops(cluster)._wait(slow_success, 2, "late")


def test_lost_source_still_assigned_blocks_restore(cluster: FakeCluster) -> None:
    cluster.known[0] = node("a", "light", ready=False)
    cluster.ghost = Task("old", "a", "running", None, wanted=True)
    with pytest.raises(OpsError, match="withdraw"):
        ops(cluster).move("heavy", source_off="a")
    assert not cluster.restored_on


def test_new_task_during_stop_prevents_restore(cluster: FakeCluster, monkeypatch: pytest.MonkeyPatch) -> None:
    scale = cluster.scale

    def delayed_exit(service: str, replicas: int) -> None:
        scale(service, replicas)
        if replicas == 0:
            cluster.ghost = Task("replacement", "a", "running", None, wanted=False)

    monkeypatch.setattr(cluster, "scale", delayed_exit)
    with pytest.raises(OpsError, match="did not stop"):
        ops(cluster).restore()
    assert not cluster.restored_on


def test_a_lost_node_uses_the_newest_copy_and_says_how_old_it_is(cluster: FakeCluster) -> None:
    with pytest.raises(OpsError, match="still ready"):
        ops(cluster).move("heavy", source_off="a")
    cluster.known[0] = node("a", "light", ready=False)
    cluster.final_copy = False
    cluster.ghost = Task("old", "a", "running", None, wanted=False)  # Swarm never hears that this task ended
    with pytest.raises(OpsError, match="belong to a, not to b"):
        ops(cluster).move("heavy", source_off="b")
    result = ops(cluster).move("heavy", source_off="a")
    assert result.snapshot == "1-990" and result.data_age_seconds >= 10


def test_a_deploy_that_fails_after_the_restore_says_what_to_do(cluster: FakeCluster) -> None:
    said: list[str] = []
    cluster.deploy_fails = True
    with pytest.raises(OpsError, match="GitHub does not answer"):
        Ops(cluster, cluster.clock, Settings(_env_file=None), said.append).move("heavy")
    assert cluster.variables == {"OPENGYM_LOAD_TIER": "heavy", "OPENGYM_EPOCH": "2"}
    assert any("Do not move or restore again" in line for line in said)


def test_a_restore_in_place_uses_the_newest_good_copy_and_raises_the_epoch(cluster: FakeCluster) -> None:
    cluster.final_copy = False  # the damaged data give no good last copy
    result = ops(cluster).restore()
    assert (result.source, result.target, result.epoch, result.snapshot) == ("a", "a", 2, "1-990")
    assert result.data_age_seconds >= 10
    assert cluster.restored_on == ["node.labels.load.tier == light"]
    assert cluster.variables == {"OPENGYM_LOAD_TIER": "light", "OPENGYM_EPOCH": "2"}
    assert (cluster.replicas, cluster.deploys) == (1, 1)


def test_a_restore_can_use_an_older_copy(cluster: FakeCluster) -> None:
    cluster.copies.insert(0, cluster._copy(1, 500, final=False))
    assert ops(cluster).restore("1-500").snapshot == "1-500"


def test_a_restore_that_cannot_work_stops_nothing(cluster: FakeCluster) -> None:
    cluster.deployable = False
    with pytest.raises(OpsError, match="not the reviewed stack file"):
        ops(cluster).restore()
    assert cluster.replicas == 1 and not cluster.restored_on


def test_a_failed_restore_keeps_the_writer_stopped(cluster: FakeCluster) -> None:
    cluster.restore_fails = True
    with pytest.raises(OpsError, match="restored files differ"):
        ops(cluster).restore()
    assert cluster.replicas == 0 and cluster.variables["OPENGYM_EPOCH"] == "1"


def test_only_an_image_with_a_digest_is_deployed() -> None:
    require_digest("registry/name:1@sha256:" + "0" * 64)
    for image in ("registry/name:1", "registry/name@sha256:12"):
        with pytest.raises(OpsError, match="no digest"):
            require_digest(image)


def test_the_task_of_a_lost_node_does_not_block_a_later_move(cluster: FakeCluster) -> None:
    cluster.ghost = Task("old", "c", "running", None, wanted=False)
    assert ops(cluster).move("heavy").epoch == 2


def test_jobs_get_only_the_keepers_settings(cluster: FakeCluster) -> None:
    ops(cluster).init()
    job = cluster.jobs[-1]
    assert job.args == ("init",) and job.volume == "v"
    assert set(job.environment) == {"KEEPER_EPOCH", "RESTIC_REPOSITORY"}


def test_the_bucket_job_needs_its_proof_and_leaves_no_secret(cluster: FakeCluster) -> None:
    assert ops(cluster).bootstrap_bucket().startswith("PROVED bucket=opengym-backup")
    policy = json.loads(cluster.jobs[-1].environment["POLICY_JSON"])
    deletes = [s["Resource"] for s in policy["Statement"] if "s3:DeleteObject" in s["Action"]]
    assert deletes == [["arn:aws:s3:::opengym-backup/live/locks/*"]]
    assert not cluster.secrets


def test_variables_are_replaced_in_place_and_only_once() -> None:
    text = "# c\nexport OPENGYM_EPOCH=1\nOTHER=$(cat x)\nexport OPENGYM_LOAD_TIER=light\n"
    changed = set_variables(text, {"OPENGYM_EPOCH": "2", "OPENGYM_LOAD_TIER": "heavy"})
    assert changed == "# c\nexport OPENGYM_EPOCH=2\nOTHER=$(cat x)\nexport OPENGYM_LOAD_TIER=heavy\n"
    for bad_text, values in (
        (text, {"MISSING": "1"}),
        (text + "OPENGYM_EPOCH=9\n", {"OPENGYM_EPOCH": "2"}),
        (text, {"OTHER": "$(rm x)"}),
    ):
        with pytest.raises(OpsError):
            set_variables(bad_text, values)


def test_a_line_copied_from_the_example_file_works_and_keeps_its_comment() -> None:
    text = "export OPENGYM_EPOCH=1  # required literal: raised only by move.\n"
    assert read_variable(text, "OPENGYM_EPOCH") == "1"
    changed = set_variables(text, {"OPENGYM_EPOCH": "2"})
    assert changed == "export OPENGYM_EPOCH=2  # required literal: raised only by move.\n"
    with pytest.raises(OpsError, match="exactly once"):
        read_variable("OPENGYM_EPOCH=1#2\n", "OPENGYM_EPOCH")


def test_an_ephemeral_node_is_never_the_node_of_a_tier() -> None:
    laptop = Node("c", True, True, {"load.tier": "heavy", "node.ephemeral": "true"})
    assert the_node_of([laptop, node("b", "heavy")], "heavy").name == "b"


def test_the_variables_file_wins_over_a_shell_that_loaded_it_before_a_move() -> None:
    text = "export OPENGYM_LOAD_TIER=heavy\nOPENGYM_EPOCH='2'\n"
    assert (read_variable(text, "OPENGYM_LOAD_TIER"), read_variable(text, "OPENGYM_EPOCH")) == ("heavy", "2")
    with pytest.raises(OpsError, match="exactly once"):
        read_variable(text + "OPENGYM_EPOCH=3\n", "OPENGYM_EPOCH")


def test_a_task_that_swarm_deletes_after_listing_it_has_ended(monkeypatch: pytest.MonkeyPatch) -> None:
    task = {"ID": "b", "CreatedAt": "2", "NodeID": "n", "Status": {"State": "running"}, "DesiredState": "running"}
    answers = {
        ("docker", "service", "ps"): (0, "a\nb\n", ""),
        ("docker", "inspect", "--type"): (
            1,
            json.dumps([task]),
            "Error response from daemon: task a not found\n",
        ),
        ("docker", "node", "ls"): (0, "n\n", ""),
        ("docker", "node", "inspect"): (0, json.dumps([{"ID": "n", "Description": {"Hostname": "host"}}]), ""),
    }

    def run(args: tuple[str, ...], **_: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args, *answers[args[:3]])

    monkeypatch.setattr("opengym_ops.adapters.docker_cli.subprocess.run", run)
    docker = DockerCli(Settings(_env_file=None))
    assert [(t.id, t.node) for t in docker.tasks("s")] == [("b", "host")]
    answers["docker", "inspect", "--type"] = (1, "[]", "Cannot connect to the Docker daemon\n")
    with pytest.raises(OpsError, match="Cannot connect"):
        docker.tasks("s")


def test_a_command_that_hangs_is_an_error(tmp_path: Path) -> None:
    docker = DockerCli(Settings(_env_file=None, root=tmp_path))
    with pytest.raises(OpsError, match="did not answer within 1 s"):
        docker._run(sys.executable, "-c", "import time; time.sleep(30)", limit=1)


@pytest.mark.skipif(sys.platform == "win32", reason="the manager is Linux; Windows has no flock")
def test_a_second_move_is_refused_at_once(tmp_path: Path) -> None:
    first, second = (DockerCli(Settings(_env_file=None, root=tmp_path)) for _ in range(2))
    with first.exclusive(), pytest.raises(OpsError, match="another move is running"), second.exclusive():
        pass
    with second.exclusive():
        pass
