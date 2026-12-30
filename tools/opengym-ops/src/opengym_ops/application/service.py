"""Use cases: bucket, first start, inspection, restore check and the move between nodes."""

import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from importlib.resources import files

from pydantic import BaseModel, ValidationError

from opengym_ops.application.ports import Clock, Cluster
from opengym_ops.domain.errors import OpsError
from opengym_ops.domain.models import ApiSpec, Job, Node, Report, Restored, Task
from opengym_ops.domain.rules import final_since, has_ended, require_digest, the_node_of, usable_target, writers
from opengym_ops.settings import START_LIMIT_SECONDS, Settings

STOP_LIMIT_SECONDS = 240


@dataclass(slots=True)
class MoveResult:
    source: str
    target: str
    epoch: int
    snapshot: str
    users: int
    data_age_seconds: int
    downtime_seconds: float
    steps: dict[str, float] = field(default_factory=dict)


def _parse[M: BaseModel](model: type[M], output: str) -> M:
    """The job's last JSON line; its log lines come before it."""
    lines = [line for line in output.splitlines() if line.startswith("{")]
    if not lines:
        raise OpsError("the job printed no result")
    try:
        return model.model_validate_json(lines[-1])
    except ValidationError as exc:
        raise OpsError(f"the job's result has an unexpected shape: {exc.error_count()} problems") from exc


class Ops:
    def __init__(self, cluster: Cluster, clock: Clock, settings: Settings, say: Callable[[str], None]) -> None:
        self._cluster = cluster
        self._clock = clock
        self._settings = settings
        self._say = say
        self._api = f"{settings.stack}_opengym-api"

    def bootstrap_bucket(self) -> str:
        """Creates the bucket and its limited key, and proves what that key cannot do."""
        spec = self._cluster.spec({})
        bucket = spec.environment["RESTIC_REPOSITORY"].removeprefix("s3:http://rustfs:9000/").split("/")[0]
        root = self._cluster.secrets_of(self._settings.rustfs_service)
        assets = files("opengym_ops") / "assets"
        mounted = [(root["rustfs_access_key"], "rustfs_access_key"), (root["rustfs_secret_key"], "rustfs_secret_key")]
        temporary = []
        try:
            for secret in spec.secrets:
                if secret.target in {"s3_access_key", "s3_secret_key"}:
                    name = f"{self._settings.stack}-bootstrap-{secret.target}"
                    self._cluster.ensure_secret(name, secret.file)
                    temporary.append(name)
                    mounted.append((name, secret.target))
            output = self._cluster.run_job(
                Job(
                    name=f"{self._settings.stack}-bootstrap",
                    image=self._settings.rc_image,
                    entrypoint="sh",
                    args=("-c", (assets / "bootstrap-bucket.sh").read_text(encoding="utf-8")),
                    constraints=(f"node.labels.load.tier == {spec.tier}", "node.labels.node.ephemeral != true"),
                    networks=(self._settings.shared_network,),
                    environment={
                        "BUCKET": bucket,
                        "POLICY_JSON": (assets / "policy.json").read_text(encoding="utf-8").replace("@BUCKET@", bucket),
                    },
                    secrets=tuple(mounted),
                )
            )
        finally:
            for name in temporary:
                self._cluster.remove_secret(name)
        proof = [line for line in output.splitlines() if line.startswith("PROVED ")]
        if len(proof) != 1:
            raise OpsError("the bucket job ended without its proof")
        return proof[0]

    def init(self) -> None:
        """A new instance on the empty volume of the node the stack points at."""
        spec = self._cluster.spec({})
        usable_target(self._cluster.nodes(), spec.tier)
        self._ready_to_deploy(spec)
        self._keeper_job(spec, "init", ("init",), volume=True)

    def report(self) -> Report:
        return self._report(self._cluster.spec({}))

    def move(self, tier: str, *, source_off: str | None = None) -> MoveResult:
        """`source_off` names the old node, which the caller has confirmed to be switched off."""
        with self._cluster.exclusive():  # two moves would restore the same epoch twice
            return self._move(tier, source_off)

    def _move(self, tier: str, source_off: str | None) -> MoveResult:
        steps: dict[str, float] = {}
        now = self._cluster.spec({})
        nodes = self._cluster.nodes()
        source, target = the_node_of(nodes, now.tier), usable_target(nodes, tier)
        if source.name == target.name:
            raise OpsError(f"openGym already belongs to {source.name}")
        source_lost = source_off is not None
        if source_lost and source_off != source.name:
            raise OpsError(f"the data belong to {source.name}, not to {source_off}")
        if source_lost and source.ready:
            raise OpsError(f"{source.name} is still ready; a normal move loses nothing")
        if not source_lost and not source.ready:
            raise OpsError(f"{source.name} is not ready, so it cannot make a last copy; see --source-is-off")
        free = self._cluster.free_addresses(self._settings.shared_network)
        if free < self._settings.min_free_addresses:
            raise OpsError(f"only {free} addresses are left on {self._settings.shared_network}")
        after = self._cluster.spec({"OPENGYM_LOAD_TIER": tier, "OPENGYM_EPOCH": str(now.epoch + 1)})

        with self._timed(steps, "check that the stack can be deployed"):
            self._ready_to_deploy(after)

        # Both steps also fetch the images on the target while openGym still runs.
        with self._timed(steps, "fetch the web image on the target"):
            self._cluster.run_job(self._web_image_job(after))
        with self._timed(steps, "check the store from the target"):
            known = self._report(after)
            if known.newest_verified is None or known.newest_verified.epoch != now.epoch:
                raise OpsError(f"the store holds no verified copy of epoch {now.epoch}")

        stopped_at, began = self._clock.unix(), self._clock.elapsed()
        if source_lost:
            snapshot = known.newest_verified
            self._cluster.scale(self._api, 0)
            # The operator confirms power-off separately. Verify Swarm withdrew its assignment too.
            self._wait(
                lambda: not writers(self._cluster.tasks(self._api)),
                STOP_LIMIT_SECONDS,
                "Swarm did not withdraw the old writer",
            )
            if the_node_of(self._cluster.nodes(), now.tier).ready:
                raise OpsError("source returned during withdrawal; verify power-off before restoring")
        else:
            with self._timed(steps, "stop and last copy"):
                self._stop()
            try:
                with self._timed(steps, "find the last copy"):
                    snapshot = final_since(self._report(after).newest_final, now.epoch, stopped_at)
            except OpsError:
                self._cluster.scale(self._api, 1)
                raise
        try:
            restored = self._restore_job(steps, after, snapshot.id)
        except OpsError:
            if not source_lost:
                self._start_again(source)
            raise
        downtime = self._take_over(steps, after, target, restored.restored.users, began)
        age = 0 if not source_lost else max(0, stopped_at - snapshot.unix)
        return MoveResult(source.name, target.name, after.epoch, snapshot.id, snapshot.users, age, downtime, steps)

    def restore(self, snapshot: str | None = None) -> MoveResult:
        """Puts a good copy on the node openGym already runs on. The keeper keeps the replaced files in /state/aside."""
        with self._cluster.exclusive():
            return self._restore(snapshot)

    def _restore(self, wanted: str | None) -> MoveResult:
        steps: dict[str, float] = {}
        now = self._cluster.spec({})
        node = usable_target(self._cluster.nodes(), now.tier)
        after = self._cluster.spec({"OPENGYM_EPOCH": str(now.epoch + 1)})
        with self._timed(steps, "check that the stack can be deployed"):
            self._ready_to_deploy(after)
        with self._timed(steps, "check the store"):
            if self._report(after).newest_verified is None:
                raise OpsError("the store holds no verified copy")

        stopped_at, began = self._clock.unix(), self._clock.elapsed()
        with self._timed(steps, "stop"):
            self._stop()  # its last copy is tagged damaged or suspect, so it is not chosen below
        try:
            if wanted is None:
                newest = self._report(after).newest_verified
                if newest is None:
                    raise OpsError("the store holds no verified copy")
                wanted = newest.id
        except OpsError:
            self._start_again(node)
            raise
        # Once a restore is submitted the volume may still be changing, even after a timeout.
        chosen = self._restore_job(steps, after, wanted).restored
        downtime = self._take_over(steps, after, node, chosen.users, began)
        age = max(0, stopped_at - chosen.unix)
        return MoveResult(node.name, node.name, after.epoch, chosen.id, chosen.users, age, downtime, steps)

    def _ready_to_deploy(self, spec: ApiSpec) -> None:
        if self._settings.require_image_digest:
            require_digest(spec.image)
        self._cluster.check_deployable()

    def _restore_job(self, steps: dict[str, float], after: ApiSpec, snapshot: str) -> Restored:
        with self._timed(steps, "restore and compare every hash"):
            output = self._keeper_job(after, "restore", ("restore", "--snapshot", snapshot), volume=True)
            restored = _parse(Restored, output)
            if not restored.restored.id.startswith(snapshot) or restored.epoch != after.epoch:
                raise OpsError("the job restored something else than the chosen copy")
            return restored

    def _start_again(self, node: Node) -> None:
        self._say(f"The variables are unchanged; openGym starts again on {node.name}.")
        self._cluster.scale(self._api, 1)

    def _take_over(self, steps: dict[str, float], after: ApiSpec, node: Node, users: int, began: float) -> float:
        """From here the restored volume owns the data: going back is another move. Returns the downtime."""
        with self._timed(steps, "deploy"):
            self._cluster.save_variables({"OPENGYM_LOAD_TIER": after.tier, "OPENGYM_EPOCH": str(after.epoch)})
            try:
                self._cluster.deploy()
            except OpsError:
                self._say(
                    f"The data are ready on {node.name} as epoch {after.epoch} and the variables are saved. Do not "
                    "move or restore again: remove the cause below, then deploy the stack apps-opengym."
                )
                raise
            self._wait(lambda: self._runs_on(node.name), START_LIMIT_SECONDS, f"openGym does not run on {node.name}")
        downtime = self._clock.elapsed() - began
        with self._timed(steps, "first copy after the start"):
            self._wait(lambda: self._copied(after, users), START_LIMIT_SECONDS, f"{node.name} made no good copy")
        return downtime

    def _stop(self) -> None:
        initial = self._cluster.tasks(self._api)
        stopping = writers(initial)
        old_history = {task.id for task in initial if not task.wanted}

        def stopped() -> bool:
            tasks = self._cluster.tasks(self._api)
            stopping.update(task.id for task in tasks if task.id not in old_history)
            return not writers(tasks) and has_ended(tasks, stopping)

        try:
            self._cluster.scale(self._api, 0)
            self._wait(stopped, STOP_LIMIT_SECONDS, "openGym did not stop")
        except OpsError:
            self._cluster.scale(self._api, 1)
            raise

    def _runs_on(self, node: str) -> bool:
        """Both services are healthy there; Swarm calls a task running only after its health check passed."""
        return all(self._nodes_running(service) == [node] for service in (self._api, f"{self._settings.stack}_web"))

    def _nodes_running(self, service: str) -> list[str]:
        running: list[Task] = [t for t in self._cluster.tasks(service) if t.wanted and t.state == "running"]
        return [t.node for t in running]

    def _copied(self, spec: ApiSpec, users: int) -> bool:
        newest = self._report(spec).newest_verified
        return newest is not None and newest.epoch == spec.epoch and newest.users == users

    def _report(self, spec: ApiSpec) -> Report:
        return _parse(Report, self._keeper_job(spec, "report", ("report",), volume=False))

    def _keeper_job(self, spec: ApiSpec, name: str, args: tuple[str, ...], *, volume: bool) -> str:
        constraints = ("node.labels.node.ephemeral != true",)
        if volume:
            constraints = (f"node.labels.load.tier == {spec.tier}", *constraints)
        for secret in spec.secrets:
            self._cluster.ensure_secret(secret.name, secret.file)
        return self._cluster.run_job(
            Job(
                name=f"{self._settings.stack}-{name}",
                image=spec.image,
                args=args,
                constraints=constraints,
                networks=(self._settings.shared_network,),
                environment={
                    k: v for k, v in spec.environment.items() if k.startswith(("KEEPER_", "RESTIC_", "GOMAXPROCS"))
                },
                secrets=tuple((s.name, s.target) for s in spec.secrets),
                volume=spec.volume if volume else None,
                user="1000:1000",
            )
        )

    def _web_image_job(self, spec: ApiSpec) -> Job:
        return Job(
            name=f"{self._settings.stack}-web-image",
            image=spec.web_image,
            entrypoint="true",
            args=(),
            constraints=(f"node.labels.load.tier == {spec.tier}", "node.labels.node.ephemeral != true"),
            networks=(),
        )

    def _wait(self, done: Callable[[], bool], limit: float, otherwise: str) -> None:
        end = self._clock.elapsed() + limit
        while self._clock.elapsed() < end:
            ready = done()
            if self._clock.elapsed() >= end:
                break
            if ready:
                return
            self._clock.sleep(min(2, max(0, end - self._clock.elapsed())))
        raise OpsError(f"{otherwise} within {limit:.0f} s")

    @contextmanager
    def _timed(self, steps: dict[str, float], name: str) -> Iterator[None]:
        began = self._clock.elapsed()
        yield
        steps[name] = round(self._clock.elapsed() - began, 1)
        self._say(f"{steps[name]:>7.1f} s  {name}")


def as_json(value: BaseModel | MoveResult) -> str:
    if isinstance(value, BaseModel):
        return value.model_dump_json()
    return json.dumps({name: getattr(value, name) for name in value.__slots__})
