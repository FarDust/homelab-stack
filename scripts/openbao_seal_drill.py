#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["cryptography", "httpx", "pyjwt", "rich", "typer"]
# ///
"""Rehearse the OpenBao seal change on throwaway containers; as decided in docs/adr/openbao_auto_unseal_adr.md.

Every container, volume and key is created here with a random prefix and removed at the end. Shares, tokens and seal keys stay in
memory or in a private temporary directory; the report holds step names, states and durations only. The configuration files under
stacks/main/configs/openbao are mounted as they are, so the drill proves the files that a deployment would use.
"""

from __future__ import annotations

import json
import secrets
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any

import httpx
import jwt
import typer
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from rich.console import Console

ROOT = Path(__file__).resolve().parents[1]
CONFIGS = ROOT / "stacks" / "main" / "configs"
OPENBAO = CONFIGS / "openbao"
CURRENT_IMAGE = "quay.io/openbao/openbao:2.1.0"
TARGET_IMAGE = "quay.io/openbao/openbao:2.6.6@sha256:91f37e006ca5a1ea274b146c5406e2abfb67e5338267ce56c0874285879d9e2d"
NEXT_IMAGE = "quay.io/openbao/openbao:2.7.4@sha256:6e7c059d654591ae0bc342e9d86d7f8e8c63ecc3353d1b7ea9087da302969908"
BLACKBOX_IMAGE = "prom/blackbox-exporter:v0.29.1@sha256:ea1c7aa3ef3f307cd03e85f34abb604478ccb90b567fc690da0cd9776da76b13"
# Same start command as stacks/main/identity.yml.
START = "chown -R 100:1000 /openbao/data && exec bao server -config=/openbao/config/config.hcl"
SEAL_QUERY = "sealedcode=299&uninitcode=298"
SENTINEL_PATH = "secret/data/services/postgres/drill"

app = typer.Typer(add_completion=False)
console = Console(stderr=True)


class DrillError(RuntimeError):
    """A step did not reach its expected state."""


def docker(*args: str, check: bool = True) -> str:
    done = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=300, check=False)
    if check and done.returncode != 0:
        raise DrillError(f"docker {args[0]} failed: {done.stderr.strip()[-600:]}")
    return done.stdout.strip()


def expect(condition: bool, message: str) -> None:
    if not condition:
        raise DrillError(message)


def wait_for(probe: Callable[[], bool], what: str, timeout: float = 60) -> float:
    started = time.monotonic()
    while time.monotonic() - started < timeout:
        try:
            if probe():
                return round(time.monotonic() - started, 2)
        except httpx.TransportError:
            pass
        time.sleep(0.1)
    raise DrillError(f"timed out waiting for {what}")


@dataclass
class Node:
    """One OpenBao container over a named volume."""

    lab: Lab
    name: str
    volume: str
    image: str
    config: Path
    seal_key: Path | None = None

    def start(self) -> Node:
        mounts = ["-v", f"{self.volume}:/openbao/data", "-v", f"{self.config}:/openbao/config/config.hcl:ro"]
        if self.seal_key:
            mounts += ["-v", f"{self.seal_key}:/run/secrets/openbao_static_seal_key:ro"]
        docker(
            "run", "-d", "--name", self.name, "--network", self.lab.prefix, "--label", f"openbao-drill={self.lab.prefix}",
            "--memory", "256m", "--memory-swap", "256m", "--cpus", "1", "--pids-limit", "128", "--cap-add", "IPC_LOCK",
            "--user", "root", "-p", "127.0.0.1::8200", *mounts, "--entrypoint", "sh", self.image, "-c", START,
        )  # fmt: skip
        return self

    @property
    def url(self) -> str:
        return "http://" + docker("port", self.name, "8200/tcp").splitlines()[0]

    def call(self, method: str, path: str, token: str | None = None, body: dict[str, Any] | None = None) -> httpx.Response:
        headers = {"X-Vault-Token": token} if token else {}
        return httpx.request(method, f"{self.url}/v1/{path}", headers=headers, json=body, timeout=20)

    def ok(self, method: str, path: str, token: str | None = None, body: dict[str, Any] | None = None) -> dict[str, Any]:
        response = self.call(method, path, token, body)
        expect(response.is_success, f"{method} {path} answered {response.status_code}")
        return response.json() if response.content else {}

    def health(self) -> int:
        return self.call("GET", f"sys/health?{SEAL_QUERY}").status_code

    def seal_status(self) -> dict[str, Any]:
        return self.ok("GET", "sys/seal-status")

    def wait_answer(self) -> None:
        wait_for(lambda: self.health() > 0, f"{self.name} to answer")

    def wait_unsealed(self) -> float:
        return wait_for(lambda: self.health() == 200, f"{self.name} to be unsealed and active")

    def unseal(self, shares: list[str], *, migrate: bool = False) -> None:
        for share in shares:
            self.ok("PUT", "sys/unseal", body={"key": share, "migrate": migrate})
        self.wait_unsealed()

    def remove(self) -> None:
        docker("rm", "-f", self.name)

    def last_error(self) -> str:
        lines = docker("logs", self.name, check=False).splitlines() + self.stderr().splitlines()
        errors = [line for line in lines if "error" in line.lower()]
        return errors[-1].strip()[-300:] if errors else ""

    def stderr(self) -> str:
        return subprocess.run(["docker", "logs", self.name], capture_output=True, text=True, timeout=60, check=False).stderr

    def refusal(self) -> str:
        """Why the store did not open. Fails when it opens or gives no reason."""
        time.sleep(8)
        expect(self.exited() or self.health() != 200, f"{self.name} opened")
        reason = self.last_error()
        expect(bool(reason), f"{self.name} stayed closed without an error in its log")
        return reason

    def exited(self) -> bool:
        return docker("inspect", "-f", "{{.State.Running}}", self.name) == "false"


@dataclass
class Store:
    """What the holder of the store knows. Never printed."""

    shares: list[str] = field(repr=False)
    root: str = field(repr=False)
    sentinel: str = field(repr=False)
    signing_key: ec.EllipticCurvePrivateKey = field(repr=False)

    def login(self, node: Node) -> str:
        now = int(time.time())
        claims = {"sub": "drill", "aud": "trust-agent", "iat": now, "exp": now + 120, "realm_access": {"roles": ["trust-agent-admin"]}}
        token = jwt.encode(claims, self.signing_key, algorithm="ES256")
        return node.ok("POST", "auth/jwt/login", body={"role": "trust-agent", "jwt": token})["auth"]["client_token"]

    def check(self, node: Node) -> None:
        """The sentinel is readable through the same JWT role and policy that the consumer uses."""
        data = node.ok("GET", SENTINEL_PATH, self.login(node))["data"]["data"]
        expect(data == {"value": self.sentinel}, "the sentinel differs")
        denied = node.call("GET", "secret/data/services/not-granted", self.login(node)).status_code
        expect(denied == 403, f"an ungranted path answered {denied}")


@dataclass
class Lab:
    prefix: str
    work: Path
    results: list[dict[str, Any]] = field(default_factory=list)

    def file(self, name: str, content: bytes) -> Path:
        path = self.work / name
        path.write_bytes(content)
        path.chmod(0o400)
        return path

    def config(self, name: str) -> Path:
        path = self.work / name
        shutil.copyfile(OPENBAO / name, path)
        path.chmod(0o444)
        return path

    def volume(self, name: str) -> str:
        full = f"{self.prefix}-{name}"
        docker("volume", "create", "--label", f"openbao-drill={self.prefix}", full)
        return full

    def copy(self, source: str, name: str) -> str:
        target = self.volume(name)
        mounts = ["-v", f"{source}:/from:ro", "-v", f"{target}:/to"]
        docker(
            "run",
            "--rm",
            "--label",
            f"openbao-drill={self.prefix}",
            "--memory",
            "128m",
            "--user",
            "root",
            *mounts,
            "--entrypoint",
            "sh",
            CURRENT_IMAGE,
            "-c",
            "cp -a /from/. /to/",
        )
        return target

    def restore(self, source: str, target: str) -> None:
        """Put a copy back over a used volume. Emptying it first keeps later entries from mixing with the old ones."""
        script = "find /to -mindepth 1 -delete && cp -a /from/. /to/ && diff -r /from /to"
        mounts = ["-v", f"{source}:/from:ro", "-v", f"{target}:/to"]
        docker(
            "run",
            "--rm",
            "--label",
            f"openbao-drill={self.prefix}",
            "--memory",
            "128m",
            "--user",
            "root",
            *mounts,
            "--entrypoint",
            "sh",
            CURRENT_IMAGE,
            "-c",
            script,
        )

    def node(self, name: str, volume: str, image: str, config: Path, key: Path | None = None) -> Node:
        return Node(self, f"{self.prefix}-{name}", volume, image, config, key).start()

    def record(self, step: str, **facts: Any) -> None:
        self.results.append({"step": step, "ok": True, **facts})
        console.print(f"[green]ok[/green] {step} {facts or ''}")

    def cleanup(self) -> None:
        label = f"label=openbao-drill={self.prefix}"
        for kind, listing in (("rm", ["ps", "-aq"]), ("volume", ["volume", "ls", "-q"]), ("network", ["network", "ls", "-q"])):
            ids = docker(*listing, "--filter", label).split()
            if ids:
                docker(*(["rm", "-f"] if kind == "rm" else [kind, "rm"]), *ids, check=False)


def new_store(node: Node) -> Store:
    node.wait_answer()
    init = node.ok("PUT", "sys/init", body={"secret_shares": 5, "secret_threshold": 3})
    key = ec.generate_private_key(ec.SECP256R1())
    store = Store(init["keys"], init["root_token"], secrets.token_hex(16), key)
    node.unseal(store.shares[:3])
    public = key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
    policy = (OPENBAO / "policies" / "trust-agent-admin.hcl").read_text(encoding="utf-8")
    role = json.loads((OPENBAO / "roles" / "trust-agent.json").read_text(encoding="utf-8"))
    node.ok("POST", "sys/mounts/secret", store.root, {"type": "kv-v2"})
    node.ok("POST", "sys/auth/jwt", store.root, {"type": "jwt"})
    node.ok("POST", "auth/jwt/config", store.root, {"jwt_validation_pubkeys": [public]})
    node.ok("PUT", "sys/policies/acl/trust-agent-admin", store.root, {"policy": policy})
    node.ok("POST", "auth/jwt/role/trust-agent", store.root, role)
    wait_for(lambda: node.call("POST", SENTINEL_PATH, store.root, {"data": {"value": store.sentinel}}).is_success, "the KV mount")
    store.check(node)
    return store


def probe(lab: Lab, exporter: str, target: str) -> tuple[int, int]:
    """(probe_success, status code) as the deployed blackbox module reports them."""
    base = "http://" + docker("port", exporter, "9115/tcp").splitlines()[0]
    url = f"http://{target}:8200/v1/sys/health?{SEAL_QUERY}"
    text = httpx.get(f"{base}/probe", params={"module": "openbao_unsealed", "target": url}, timeout=20).text
    values = dict(line.rsplit(" ", 1) for line in text.splitlines() if line and not line.startswith("#"))
    return int(float(values["probe_success"])), int(float(values["probe_http_status_code"]))


def rehearse(lab: Lab) -> None:
    docker("network", "create", "--label", f"openbao-drill={lab.prefix}", lab.prefix)
    shamir, static, rollback = (lab.config(n) for n in ("config.hcl", "config.static-seal.hcl", "config.static-seal-rollback.hcl"))
    key = lab.file("seal.key", secrets.token_bytes(32))
    wrong_key = lab.file("wrong.key", secrets.token_bytes(32))
    data = lab.volume("data")

    # Today: every restart leaves the store sealed.
    node = lab.node("a", data, CURRENT_IMAGE, shamir)
    store = new_store(node)
    docker("restart", node.name)
    node.wait_answer()
    expect(node.health() == 299, "the current setup did not start sealed")
    lab.record("current version with shares starts sealed after a restart", health=299)

    exporter = f"{lab.prefix}-blackbox"
    blackbox = lab.work / "blackbox.yml"
    shutil.copyfile(CONFIGS / "blackbox" / "blackbox.yml", blackbox)
    blackbox.chmod(0o444)
    docker(
        "run", "-d", "--name", exporter, "--network", lab.prefix, "--label", f"openbao-drill={lab.prefix}", "--memory", "64m",
        "-p", "127.0.0.1::9115", "-v", f"{blackbox}:/b.yml:ro", BLACKBOX_IMAGE, "--config.file=/b.yml",
    )  # fmt: skip
    wait_for(lambda: probe(lab, exporter, node.name)[1] == 299, "the probe to see the sealed store")
    expect(probe(lab, exporter, node.name) == (0, 299), "a sealed store must fail the probe with 299")
    node.unseal(store.shares[:3])
    expect(probe(lab, exporter, node.name) == (1, 200), "an unsealed store must pass the probe")
    store.check(node)
    shares_only = {"on the current version": node.call("GET", "sys/generate-root/attempt").status_code}
    lab.record("the alert probe tells sealed (299) from unsealed (200)")

    # Upgrade with the shares unchanged.
    node.remove()
    before_upgrade = lab.copy(data, "before-upgrade")
    expect(probe(lab, exporter, node.name)[0] == 0 and probe(lab, exporter, node.name)[1] != 299, "an absent store must not read as sealed")
    node = lab.node("b", data, TARGET_IMAGE, shamir)
    node.wait_answer()
    expect(node.health() == 299, "the upgraded store should still use the shares")
    node.unseal(store.shares[:3])
    store.check(node)
    lab.record("upgrade in place, opened with the same shares", version=node.seal_status()["version"])
    shares_only["after the upgrade"] = node.call("GET", "sys/generate-root/attempt").status_code
    expect(
        shares_only["on the current version"] == 200 and shares_only["after the upgrade"] >= 400, f"generate-root answered {shares_only}"
    )
    lab.record("the upgrade closes the generate-root route that needs only shares", status=shares_only)

    # Shamir to static key.
    node.remove()
    before_migration = lab.copy(data, "before-migration")
    node = lab.node("c", data, TARGET_IMAGE, static, key)
    node.wait_answer()
    status = node.seal_status()
    expect(status["sealed"] and status["migration"], "the store did not enter migration mode")
    node.ok("PUT", "sys/unseal", body={"key": store.shares[0], "migrate": True})
    refused = node.call("PUT", "sys/unseal", body={"key": store.shares[1]}).status_code
    expect(refused >= 400 and node.seal_status()["sealed"], "a share without the migrate flag was accepted during the migration")
    lab.record("a share without the migrate flag is refused during the migration", status=refused)
    node.ok("PUT", "sys/unseal", body={"reset": True})
    node.unseal(store.shares[:3], migrate=True)
    status = node.seal_status()
    expect(not status["migration"] and status["type"] == "static", "the seal is not static after the migration")
    store.check(node)
    lab.record("migration to the static key", seal=status["type"], recovery_seal=status["recovery_seal"])

    # The behaviour the change is for.
    docker("restart", node.name)
    timings = {"restart": node.wait_unsealed()}
    store.check(node)
    # What Swarm does after a node stall: the old task dies by SIGKILL and a new container takes over the volume.
    docker("kill", node.name)
    node.remove()
    node = lab.node("d", data, TARGET_IMAGE, static, key)
    timings["killed and replaced"] = node.wait_unsealed()
    store.check(node)
    lab.record("comes back unsealed with nobody present", seconds=timings)

    # Backup of the running store, opened elsewhere.
    backup = lab.copy(data, "backup")
    restored = lab.node("restored", lab.copy(backup, "restored"), TARGET_IMAGE, static, key)
    seconds = restored.wait_unsealed()
    store.check(restored)
    restored.remove()
    lab.record("a restored backup opens with the seal key", seconds=seconds)
    for name, candidate in (("the wrong key", wrong_key), ("no key file", None)):
        bad = lab.node("bad", lab.copy(backup, f"bad-{secrets.token_hex(2)}"), TARGET_IMAGE, static, candidate)
        reason = bad.refusal()
        expect(
            "seal" in reason.lower() or "key" in reason.lower(), f"the backup did not open with {name}, but for another reason: {reason}"
        )
        lab.record(f"a restored backup stays closed with {name}", reason=reason)
        bad.remove()
    # The shares alone, under the configuration that would accept them.
    bad = lab.node("bad", lab.copy(backup, "bad-shares"), TARGET_IMAGE, shamir)
    time.sleep(8)
    answers: list[int] = []
    if not bad.exited():
        for migrate in (False, True):
            answers += [bad.call("PUT", "sys/unseal", body={"key": s, "migrate": migrate}).status_code for s in store.shares[:3]]
        time.sleep(3)
        expect(bad.health() != 200, "the shares alone opened a backup taken after the migration")
    lab.record("a restored backup stays closed with the shares alone", unseal_answers=answers, reason=bad.last_error())
    bad.remove()

    # Rollback one: move the live store back to the shares.
    node.remove()
    node = lab.node("e", data, TARGET_IMAGE, rollback, key)
    node.wait_answer()
    expect(node.seal_status()["migration"], "the rollback did not enter migration mode")
    node.unseal(store.shares[:3], migrate=True)
    node.remove()
    node = lab.node("f", data, TARGET_IMAGE, shamir)
    node.wait_answer()
    expect(node.health() == 299 and node.seal_status()["type"] == "shamir", "the store is not back on shares")
    node.unseal(store.shares[:3])
    store.check(node)
    node.remove()
    lab.record("rollback to the original shares, without the seal key")

    # Rollback two: the copies taken before each change.
    lab.restore(before_migration, data)
    node = lab.node("g", data, TARGET_IMAGE, shamir)
    node.wait_answer()
    node.unseal(store.shares[:3])
    store.check(node)
    node.remove()
    lab.restore(before_upgrade, data)
    node = lab.node("h", data, CURRENT_IMAGE, shamir)
    node.wait_answer()
    node.unseal(store.shares[:3])
    store.check(node)
    node.remove()
    lab.record("the copies from before each change, restored over the used volume, open with the shares")

    # Next step after this change: the file backend is gone in 2.7.
    source = lab.copy(backup, "next-source")
    target = lab.volume("next-target")
    migrate = lab.file(
        "migrate.hcl", b'storage_source "file" {\n  path = "/from"\n}\nstorage_destination "pebbledb" {\n  path = "/to"\n}\n'
    )
    docker(
        "run", "--rm", "--label", f"openbao-drill={lab.prefix}", "--memory", "256m", "--user", "root", "-v", f"{source}:/from", "-v", f"{target}:/to", "-v", f"{migrate}:/m.hcl:ro",
        "--entrypoint", "bao", NEXT_IMAGE, "operator", "migrate", "-config=/m.hcl",
    )  # fmt: skip
    text = static.read_text(encoding="utf-8").replace('storage "file"', 'storage "pebbledb"')
    node = lab.node("next", target, NEXT_IMAGE, lab.file("next.hcl", text.encode()), key)
    seconds = node.wait_unsealed()
    store.check(node)
    lab.record("2.7 opens the same store after a storage migration", version=node.seal_status()["version"], seconds=seconds)


@app.command()
def main(report: Annotated[Path | None, typer.Option(help="Write the step results as JSON to this file.")] = None) -> None:
    """Run the whole rehearsal; exits 1 at the first step that differs."""
    with tempfile.TemporaryDirectory(prefix="openbao-drill-") as work:
        lab = Lab(f"openbao-drill-{secrets.token_hex(4)}", Path(work))
        error: str | None = None
        try:
            rehearse(lab)
        except (DrillError, httpx.HTTPError, subprocess.SubprocessError) as exc:
            error = f"{type(exc).__name__}: {exc}"
            for name in docker("ps", "-a", "--filter", f"label=openbao-drill={lab.prefix}", "--format", "{{.Names}}").split():
                console.print(f"--- {name}\n" + "\n".join(docker("logs", "--tail", "15", name, check=False).splitlines()))
        finally:
            lab.cleanup()
    result = {"passed": error is None, "error": error, "steps": lab.results}
    if report:
        report.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result, indent=2))
    if error:
        raise typer.Exit(1)


if __name__ == "__main__":
    app()
