#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["typer"]
# ///
"""Proof of the real `opengym-ops` commands on a throwaway Swarm of two nodes, each a Docker daemon in a container.

Deploys the real stacks/apps/opengym.yml with invented data, moves it to the other node and back, loses a node, and
prints the times. Both nodes share one machine, so the times are not those of two real machines. Removes all it created.
"""

import json
import secrets
import subprocess
import time
from pathlib import Path

import typer

REPO = Path(__file__).parents[3]
DIND = "docker:29-dind"
CLI = "docker:29-cli"
RUSTFS = "rustfs/rustfs:1.0.4@sha256:ed9210d6411d77ffceb70d94b964a3cb7d225983368bc25bebe01e995293dcc2"
KEEPER = "opengym-keeper:drill"
API = "apps-opengym_opengym-api"
WEB = "apps-opengym_web"
OUTPUT_LIMIT = 3000


def docker(*args: str, stdin: str | None = None, check: bool = True) -> str:
    done = subprocess.run(["docker", *args], capture_output=True, text=True, input=stdin, check=False)
    if check and done.returncode != 0:
        text = (done.stdout + done.stderr)[-OUTPUT_LIMIT:]
        raise RuntimeError(f"docker {' '.join(args[:4])} failed ({done.returncode}): {text}")
    return done.stdout.strip()


def limit(memory: str) -> list[str]:
    """A memory limit without swap."""
    return ["--memory", memory, "--memory-swap", memory]


class Drill:
    def __init__(self, prefix: str, image: str) -> None:
        self.prefix, self.image = prefix, image
        self.failed: list[str] = []
        self.mine = False
        self.manager, self.worker, self.ops = (f"{prefix}-{name}" for name in ("m", "w", "ops"))

    def check(self, what: str, ok: object, detail: object = "") -> None:
        print("PASS " if ok else "FAIL ", what, detail, flush=True)
        if not ok:
            self.failed.append(what)

    def on(self, node: str, *args: str, stdin: str | None = None, check: bool = True) -> str:
        return docker("exec", "-i", node, "docker", *args, stdin=stdin, check=check)

    def wait(self, what: str, done, limit: float = 300) -> None:
        end = time.monotonic() + limit
        while True:
            try:
                if done():
                    return
            except RuntimeError:
                pass
            if time.monotonic() > end:
                raise TimeoutError(f"{what} did not happen within {limit:.0f} s")
            time.sleep(2)

    def up(self) -> None:
        docker("network", "create", self.prefix)
        self.mine = True  # the network is the claim on the prefix; Docker refuses a second one
        for node in (self.manager, self.worker):
            docker(
                "run",
                "-d",
                "--privileged",
                "--name",
                node,
                "--hostname",
                node,
                "--network",
                self.prefix,
                *limit("1500m"),
                "--cpus",
                "1.5",
                "-e",
                "DOCKER_TLS_CERTDIR=",
                DIND,
                "--host=tcp://0.0.0.0:2375",
                "--host=unix:///var/run/docker.sock",
            )
        for node in (self.manager, self.worker):
            self.wait(f"daemon {node}", lambda node=node: self.on(node, "info"), 120)
            save = subprocess.Popen(["docker", "save", self.image], stdout=subprocess.PIPE)
            subprocess.run(
                ["docker", "exec", "-i", node, "docker", "load"], stdin=save.stdout, check=True, capture_output=True
            )
            if save.wait() != 0:
                raise RuntimeError("the keeper image could not be exported")
            self.on(node, "tag", self.image, KEEPER)
        self.on(self.manager, "swarm", "init")
        token = self.on(self.manager, "swarm", "join-token", "-q", "worker")
        self.on(self.worker, "swarm", "join", "--token", token, f"{self.manager}:2377")
        self.on(self.manager, "node", "update", "--label-add", "load.tier=light", self.manager)
        self.on(self.manager, "node", "update", "--label-add", "load.tier=heavy", self.worker)
        for name in ("traefik", "traefik-public"):
            self.on(self.manager, "network", "create", "--driver", "overlay", "--attachable", name)
        for name in ("rustfs_access_key", "rustfs_secret_key"):
            self.on(self.manager, "secret", "create", name, "-", stdin=secrets.token_hex(16))
        self.on(
            self.manager,
            "service",
            "create",
            "--detach",
            "--name",
            "main-rustfs_rustfs",
            "--constraint",
            "node.role==manager",
            "--network",
            "name=traefik,alias=rustfs",
            "--secret",
            "rustfs_access_key",
            "--secret",
            "rustfs_secret_key",
            "--mount",
            "type=volume,source=rustfs,target=/data",
            "--limit-memory",
            "512M",
            "-e",
            "RUSTFS_ACCESS_KEY_FILE=/run/secrets/rustfs_access_key",
            "-e",
            "RUSTFS_SECRET_KEY_FILE=/run/secrets/rustfs_secret_key",
            "-e",
            "RUSTFS_ADDRESS=:9000",
            "-e",
            "RUSTFS_CONSOLE_ENABLE=false",
            "-e",
            "RUSTFS_VOLUMES=/data",
            RUSTFS,
        )
        self._start_operator()
        self.wait("RustFS", lambda: self.running("main-rustfs_rustfs") == [self.manager])

    def _start_operator(self) -> None:
        """The place where a person would stand on the manager: docker, uv and the repository."""
        deploy = json.dumps(
            ["docker", "stack", "deploy", "--detach=true", "-c", "stacks/apps/opengym.yml", "apps-opengym"]
        )
        docker(
            "run",
            "-d",
            "--name",
            self.ops,
            "--network",
            self.prefix,
            *limit("512m"),
            "-e",
            f"DOCKER_HOST=tcp://{self.manager}:2375",
            "-e",
            f"OPENGYM_OPS_DEPLOY_COMMAND={deploy}",
            "-w",
            "/repo",
            "--entrypoint",
            "sleep",
            CLI,
            "86400",
        )
        self.shell(
            "apk add --no-cache -q uv python3 openssl && mkdir -p /repo/secrets/opengym /repo/stacks/apps /repo/tools"
        )
        docker("cp", str(REPO / "stacks/apps/opengym.yml"), f"{self.ops}:/repo/stacks/apps/opengym.yml")
        docker("cp", str(REPO / "tools/opengym-ops"), f"{self.ops}:/repo/tools/opengym-ops")
        self.shell(
            "cd secrets/opengym; umask 077; for n in oidc_client_secret s3_access_key s3_secret_key restic_password; "
            "do openssl rand -hex 12 | tr -d '\\n' > $n; done"
        )
        values = {
            "LOCAL_DOMAIN": "example.invalid",
            "OPENGYM_API_IMAGE": KEEPER,
            "OPENGYM_INSTANCE_ID": "drill",
            "OPENGYM_EPOCH": "1",
            "OPENGYM_LOAD_TIER": "light",
            "OPENGYM_PROXY_CIDR": "192.0.2.0/24",
            "OPENGYM_ROUTE_ENABLED": "false",
        }
        self.shell("cat > .env", stdin="".join(f"{k}={v}\n" for k, v in values.items()))

    def shell(self, command: str, stdin: str | None = None) -> str:
        return docker("exec", "-i", self.ops, "sh", "-c", command, stdin=stdin)

    def gym(self, *args: str) -> str:
        command = (
            f"set -a; . ./.env; set +a; exec uv run --no-dev --project tools/opengym-ops opengym-ops {' '.join(args)}"
        )
        done = subprocess.run(
            ["docker", "exec", self.ops, "sh", "-c", command], capture_output=True, text=True, check=False
        )
        print(done.stderr[-OUTPUT_LIMIT:], flush=True)
        if done.returncode != 0:
            raise RuntimeError(f"opengym-ops {args[0]} failed ({done.returncode}): {done.stderr[-600:]}")
        return done.stdout.strip()

    def running(self, service: str) -> list[str]:
        listed = self.on(
            self.manager,
            "service",
            "ps",
            "--filter",
            "desired-state=running",
            "--format",
            "{{.Node}} {{.CurrentState}}",
            service,
        )
        return [line.split()[0] for line in listed.splitlines() if "Running" in line]

    def hashes(self, node: str) -> str:
        """Hashes of the live data files in the container that runs on this node."""
        container = self.on(node, "ps", "-q", "--filter", f"name={API}")
        return self.on(
            node, "exec", container, "sh", "-c", "cd /state/data && sha256sum db.json state-*.json uploads/*/*"
        )

    def answers(self, node: str) -> bool:
        """openGym through its web service, as Traefik would reach it."""
        container = self.on(node, "ps", "-q", "--filter", f"name={WEB}")
        health = self.on(node, "exec", container, "wget", "-qO-", "http://127.0.0.1:8080/api/health", check=False)
        return health.startswith("{") and json.loads(health)["ok"] and json.loads(health)["users"] == 1

    def seed(self) -> None:
        """Invented profile, 200 workouts and a 1 MB photo, written before openGym's first start."""
        user = "u-invented"
        workouts = [
            {"id": f"w-{n}", "d": f"2026-{n % 12 + 1:02}-{n % 28 + 1:02}", "name": "Invented"} for n in range(200)
        ]
        # openGym rewrites this file when it stops; written in its own format, the hash stays the same.
        accounts = {
            "users": [{"id": user, "name": "Invented"}],
            "creds": [],
            "subs": [],
            "invites": [],
            "deviceLinks": [],
        }
        files = {
            "db.json": json.dumps(accounts, indent=2),
            f"state-{user}.json": json.dumps({"workouts": workouts, "routines": []}),
        }
        for name, text in files.items():
            self.on(
                self.manager,
                "run",
                "--rm",
                "-i",
                "--entrypoint",
                "sh",
                "-v",
                "apps-opengym_opengym_data:/state",
                KEEPER,
                "-c",
                f"cat > /state/data/{name}",
                stdin=text,
            )
        photo = (
            f"mkdir -p /state/data/uploads/{user} && cd /state/data/uploads/{user} && head -c 1000000 /dev/urandom > p"
        )
        rename = "h=$(sha256sum p | cut -d' ' -f1) && mv p $h.jpg"
        self.on(
            self.manager,
            "run",
            "--rm",
            "--entrypoint",
            "sh",
            "-v",
            "apps-opengym_opengym_data:/state",
            KEEPER,
            "-c",
            f"{photo} && {rename}",
        )

    def scenario(self) -> None:
        self.check("bootstrap-bucket prints its proof", self.gym("bootstrap-bucket").startswith("PROVED"))
        self.gym("init")
        self.seed()
        self.shell(
            "set -a; . ./.env; set +a; docker stack deploy --detach=true -c stacks/apps/opengym.yml apps-opengym"
        )
        self.wait("openGym on the first node", lambda: self.running(API) == self.running(WEB) == [self.manager], 600)
        self.wait("the first copy", lambda: json.loads(self.gym("status"))["newest_verified"], 240)
        original = self.hashes(self.manager)
        self.check("the seeded data is live on the first node", original.count("\n") == 2)

        self.check("the web service reaches it", self.answers(self.manager))

        there = json.loads(self.gym("move", "--to", "heavy"))
        print("MOVE", json.dumps(there), flush=True)
        self.check("it runs on the other node only", self.running(API) == [self.worker], there["target"])
        self.check("every data file has the same hash there", self.hashes(self.worker) == original)
        self.check("the web service on the other node reaches it at once", self.answers(self.worker))
        back = json.loads(self.gym("move", "--to", "light"))
        print("MOVE", json.dumps(back), flush=True)
        self.check(
            "moving back works and keeps every hash", self.hashes(self.manager) == original and back["epoch"] == 3
        )
        self.check("the web service reaches it after moving back", self.answers(self.manager))

        self.gym("move", "--to", "heavy")
        docker("stop", "-t", "5", self.worker)
        self.wait(
            "the lost node", lambda: "Down" in self.on(self.manager, "node", "ls", "--format", "{{.Status}}"), 120
        )
        lost = json.loads(self.gym("move", "--to", "light", "--source-is-off", self.worker))
        print("LOST", json.dumps(lost), flush=True)
        self.check(
            "after losing a node the data comes back from the store",
            self.hashes(self.manager) == original,
            lost["data_age_seconds"],
        )
        self.check("the web service reaches it after the loss", self.answers(self.manager))
        docker("start", self.worker)
        self.wait(
            "the returned node",
            lambda: "Down" not in self.on(self.manager, "node", "ls", "--format", "{{.Status}}"),
            120,
        )
        time.sleep(15)
        left = self.on(self.worker, "ps", "-q", "--filter", f"name={API}")
        self.check("no openGym runs on the returned node", not left and self.running(API) == [self.manager], left)

    def evidence(self) -> None:
        for command in (
            ["service", "ls"],
            ["service", "ps", "--no-trunc", API],
            ["service", "ps", "--no-trunc", WEB],
            ["service", "logs", "--tail", "40", API],
        ):
            print("---", *command, "\n", self.on(self.manager, *command, check=False)[-OUTPUT_LIMIT:], flush=True)

    def down(self) -> None:
        if not self.mine:
            return
        for name in (self.ops, self.worker, self.manager):
            docker("rm", "-f", "-v", name, check=False)
        docker("network", "rm", self.prefix, check=False)


def main(image: str, prefix: str = "ogt-move") -> None:
    drill = Drill(prefix, image)
    try:
        drill.up()
        drill.scenario()
    except Exception as exc:  # every failure ends with the evidence and the cleanup
        drill.check("the drill ran to its end", False, f"{type(exc).__name__}: {exc}")
        drill.evidence()
    finally:
        drill.down()
    print(f"{len(drill.failed)} failed", flush=True)
    raise typer.Exit(1 if drill.failed else 0)


if __name__ == "__main__":
    typer.run(main)
