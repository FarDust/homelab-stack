"""The move and the bucket job against a cluster in memory."""

import json

import pytest

from opengym_ops.application.service import Ops
from opengym_ops.domain.errors import OpsError
from opengym_ops.domain.models import ApiSpec, Job, Node, SecretFile, Task
from opengym_ops.domain.rules import set_variables, the_node_of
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
            image="image",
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

    def nodes(self) -> list[Node]:
        return self.known

    def tasks(self, service: str) -> list[Task]:
        name = next(n.name for n in self.known if n.labels["load.tier"] == self.variables["OPENGYM_LOAD_TIER"])
        if self.replicas == 0:
            return []
        return [Task("t", name, "running", None), *([self.ghost] if self.ghost else [])]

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

    def deploy(self) -> None:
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
    assert list(result.steps)[-1] == "first copy from the target"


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
        ({}, "light", "already belongs"),
        ({}, "absent", "exactly one permanent node; it fits: none"),
        ({"known": [node("a", "light"), node("b", "heavy"), node("c", "heavy")]}, "heavy", "b, c"),
        ({"known": [node("a", "light"), node("b", "heavy", ready=False)]}, "heavy", "not ready and active"),
        ({"known": [node("a", "light", ready=False), node("b", "heavy")]}, "heavy", "see --source-lost"),
    ],
)
def test_a_move_that_cannot_work_stops_nothing(cluster: FakeCluster, change: dict, tier: str, message: str) -> None:
    for name, value in change.items():
        setattr(cluster, name, value)
    with pytest.raises(OpsError, match=message):
        ops(cluster).move(tier)
    assert cluster.replicas == 1 and not cluster.restored_on


def test_a_lost_node_uses_the_newest_copy_and_says_how_old_it_is(cluster: FakeCluster) -> None:
    with pytest.raises(OpsError, match="still ready"):
        ops(cluster).move("heavy", source_lost=True)
    cluster.known[0] = node("a", "light", ready=False)
    cluster.final_copy = False
    cluster.ghost = Task("old", "a", "running", None, wanted=False)  # Swarm never hears that this task ended
    result = ops(cluster).move("heavy", source_lost=True)
    assert result.snapshot == "1-990" and result.data_age_seconds >= 10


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


def test_an_ephemeral_node_is_never_the_node_of_a_tier() -> None:
    laptop = Node("c", True, True, {"load.tier": "heavy", "node.ephemeral": "true"})
    assert the_node_of([laptop, node("b", "heavy")], "heavy").name == "b"
