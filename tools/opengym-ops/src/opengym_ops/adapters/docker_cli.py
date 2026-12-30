"""The Swarm manager's docker command. It runs on the manager; nothing here prints a secret or an environment value."""

import json
import os
import re
import subprocess
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from tenacity import RetryError, Retrying, retry_if_result, stop_after_delay, wait_fixed

from opengym_ops.domain.errors import OpsError
from opengym_ops.domain.models import ApiSpec, Job, Node, SecretFile, Task
from opengym_ops.domain.rules import ENDED, read_variable, set_variables
from opengym_ops.settings import START_LIMIT_SECONDS, Settings

COMMAND_LIMIT_SECONDS = 60
CHECK_LIMIT_SECONDS = 180
DEPLOY_LIMIT_SECONDS = START_LIMIT_SECONDS + 300  # its check, its submission and its wait
MOVED = ("OPENGYM_LOAD_TIER", "OPENGYM_EPOCH")


class DockerCli:
    def __init__(self, settings: Settings, environment: Mapping[str, str] | None = None) -> None:
        self._settings = settings
        self._environment = dict(os.environ if environment is None else environment)

    def _run(
        self,
        *args: str,
        extra: Mapping[str, str] | None = None,
        check: bool = True,
        limit: float = COMMAND_LIMIT_SECONDS,
    ) -> subprocess.CompletedProcess[str]:
        try:
            done = subprocess.run(
                args,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
                cwd=self._settings.root,
                env={**self._environment, **(extra or {})},
                timeout=limit,
            )
        except subprocess.TimeoutExpired as exc:
            raise OpsError(f"{' '.join(args[:3])} did not answer within {limit:.0f} s") from exc
        if check and done.returncode != 0:
            raise OpsError(f"{' '.join(args[:3])} failed: {done.stderr.strip()[-600:]}")
        return done

    def _json(self, *args: str) -> Any:
        return json.loads(self._run(*args).stdout)

    @contextmanager
    def exclusive(self) -> Iterator[None]:
        """Refuses at once when another move runs. The kernel frees the lock when the process ends in any way."""
        import fcntl  # only on the manager; the tests also run on Windows

        with (self._settings.root / f"{self._settings.env_file}.opengym-ops.lock").open("w") as file:
            try:
                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise OpsError("another move is running") from exc
            yield

    def spec(self, overrides: dict[str, str]) -> ApiSpec:
        # The caller's shell may have loaded the file before the last move.
        text = (self._settings.root / self._settings.env_file).read_text(encoding="utf-8")
        self._environment.update({name: read_variable(text, name) for name in MOVED})
        file = str(self._settings.stack_file)
        rendered = json.loads(
            self._run("docker", "compose", "-f", file, "config", "--format", "json", extra=overrides).stdout
        )
        api = rendered["services"]["opengym-api"]
        tier = re.search(r"node\.labels\.load\.tier == (\S+)", "\n".join(api["deploy"]["placement"]["constraints"]))
        if tier is None:
            raise OpsError("the stack file does not place openGym by load.tier")
        state = next(v for v in api["volumes"] if v["target"] == "/state")
        return ApiSpec(
            image=api["image"],
            web_image=rendered["services"]["web"]["image"],
            environment={k: str(v) for k, v in api["environment"].items()},
            secrets=tuple(
                SecretFile(
                    rendered["secrets"][s["source"]]["name"], s["target"], rendered["secrets"][s["source"]]["file"]
                )
                for s in api["secrets"]
            ),
            volume=f"{self._settings.stack}_{state['source']}",
            tier=tier[1],
        )

    def nodes(self) -> list[Node]:
        names = self._run("docker", "node", "ls", "--quiet").stdout.split()
        return [
            Node(
                name=n["Description"]["Hostname"],
                ready=n["Status"]["State"] == "ready",
                active=n["Spec"]["Availability"] == "active",
                labels=n["Spec"].get("Labels") or {},
            )
            for n in self._json("docker", "node", "inspect", *names)
        ]

    def tasks(self, service: str) -> list[Task]:
        ids = self._run("docker", "service", "ps", "--quiet", "--no-trunc", service).stdout.split()
        if not ids:
            return []
        names = {n["ID"]: n["Description"]["Hostname"] for n in self._all_nodes()}
        found = sorted(self._inspect_tasks(ids), key=lambda t: t["CreatedAt"], reverse=True)
        return [
            Task(
                id=t["ID"],
                node=names.get(t.get("NodeID", ""), ""),
                state=t["Status"]["State"],
                exit_code=(t["Status"].get("ContainerStatus") or {}).get("ExitCode"),
                wanted=t["DesiredState"] == "running",
            )
            for t in found
        ]

    def _inspect_tasks(self, ids: list[str]) -> list[dict[str, Any]]:
        """Swarm can delete a task after it was listed. Docker then prints the others and names the missing one."""
        done = self._run("docker", "inspect", "--type", "task", *ids, check=False)
        errors = [line for line in done.stderr.splitlines() if line.strip()]
        gone = [line for line in errors if re.search(r"task \w+ not found|No such task", line)]
        if done.returncode != 0 and (not errors or len(gone) != len(errors)):
            raise OpsError(f"docker inspect of tasks failed: {done.stderr.strip()[-600:]}")
        return json.loads(done.stdout or "[]")

    def _all_nodes(self) -> list[dict[str, Any]]:
        return self._json("docker", "node", "inspect", *self._run("docker", "node", "ls", "--quiet").stdout.split())

    def service_exists(self, service: str) -> bool:
        return self._run("docker", "service", "inspect", service, check=False).returncode == 0

    def scale(self, service: str, replicas: int) -> None:
        self._run("docker", "service", "scale", "--detach", f"{service}={replicas}")

    def ensure_secret(self, name: str, file: str) -> None:
        """An existing secret stays; the stack's own label lets the later deploy take it over."""
        if self._run("docker", "secret", "inspect", name, check=False).returncode == 0:
            return
        path = Path(file)
        if not path.is_file() or path.stat().st_size == 0:
            raise OpsError(f"secret file {path.name} is missing or empty")
        self._run(
            "docker", "secret", "create", "--label", f"com.docker.stack.namespace={self._settings.stack}", name, file
        )

    def remove_secret(self, name: str) -> None:
        self._run("docker", "secret", "rm", name, check=False)

    def secrets_of(self, service: str) -> dict[str, str]:
        spec = self._json("docker", "service", "inspect", service)[0]["Spec"]["TaskTemplate"]["ContainerSpec"]
        return {s["File"]["Name"].rsplit("/", 1)[-1]: s["SecretName"] for s in spec.get("Secrets") or []}

    def free_addresses(self, network: str) -> int:
        """Usable addresses minus service addresses, task addresses and one per node, from the manager's view."""
        found = self._json("docker", "network", "inspect", "--verbose", network)[0]
        size = 2 ** (32 - int(found["IPAM"]["Config"][0]["Subnet"].split("/")[1])) - 3
        services = (found.get("Services") or {}).values()
        used = sum((1 if s.get("VIP") else 0) + len(s.get("Tasks") or []) for s in services)
        return size - used - len(found.get("Peers") or [])

    def run_job(self, job: Job) -> str:
        command = [
            *("docker", "service", "create", "--detach", "--quiet", "--name", job.name, "--mode", "replicated-job"),
            *("--restart-condition", "none", "--with-registry-auth", "--no-healthcheck"),
            *("--limit-memory", "512M", "--limit-cpu", "1", "--cap-drop", "ALL", "--read-only"),
            *("--mount", "type=tmpfs,target=/tmp,tmpfs-size=134217728"),
        ]
        for constraint in job.constraints:
            command += ["--constraint", constraint]
        for network in job.networks:
            command += ["--network", network]
        for key, value in job.environment.items():
            command += ["--env", f"{key}={value}"]
        for name, target in job.secrets:
            owner = f",uid={job.user.split(':')[0]}" if job.user else ""
            command += ["--secret", f"source={name},target={target}{owner},mode={'0400' if job.user else '0444'}"]
        if job.volume:
            command += ["--mount", f"type=volume,source={job.volume},target=/state"]
        if job.user:
            command += ["--user", job.user]
        if job.entrypoint:
            command += ["--entrypoint", job.entrypoint]
        if self.service_exists(job.name):
            raise OpsError(f"the job {job.name} already exists; read its log, then remove it if no run is active")
        self._run(*command, job.image, *job.args)
        try:
            task = self._ended(job.name)
            logs = self._run("docker", "service", "logs", "--raw", "--no-trunc", job.name, check=False)
            if task.state != "complete" or task.exit_code not in (0, None):
                raise OpsError(
                    f"job {job.name} ended {task.state} (exit code {task.exit_code}): {logs.stderr.strip()[-600:]}"
                )
            return logs.stdout
        finally:
            self._run("docker", "service", "rm", job.name, check=False)

    def _ended(self, service: str) -> Task:
        def newest() -> Task | None:
            tasks = self.tasks(service)
            return tasks[0] if tasks and tasks[0].state in ENDED else None

        limit = self._settings.job_timeout_seconds
        until_ended = Retrying(
            stop=stop_after_delay(limit), wait=wait_fixed(1), retry=retry_if_result(lambda task: task is None)
        )
        try:
            return until_ended(newest)  # type: ignore[return-value]
        except RetryError as exc:
            raise OpsError(f"job {service} did not end within {limit} s") from exc

    def save_variables(self, values: dict[str, str]) -> None:
        path = self._settings.root / self._settings.env_file
        text = set_variables(path.read_text(encoding="utf-8"), values)
        temporary = path.with_name(f"{path.name}.opengym-ops.tmp")
        temporary.touch(mode=path.stat().st_mode & 0o777)
        temporary.write_text(text, encoding="utf-8", newline="\n")
        temporary.replace(path)
        self._environment.update(values)

    def check_deployable(self) -> None:
        self._run(*self._settings.check_command, limit=CHECK_LIMIT_SECONDS)

    def deploy(self) -> None:
        self._run(*self._settings.deploy_command, limit=DEPLOY_LIMIT_SECONDS)
