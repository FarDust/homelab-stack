#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["typer>=0.15", "rich>=13"]
# ///
"""Rehearse the loss of a primary with throwaway PostgreSQL containers and the real standby entrypoint.

Never touches a production container: it creates its own network, volumes and passwords and removes them at the end. Run it on
a build node, not on the manager. Decision record: docs/adr/keycloak_db_standby_adr.md.
"""

import secrets
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console

ENTRYPOINT = Path(__file__).resolve().parents[1] / "stacks/main/configs/postgres/standby-entrypoint.sh"
DATA = "/var/lib/postgresql/data"
console = Console(soft_wrap=True)


def docker(*args: str, check: bool = True) -> str:
    command = ["docker", *args]
    done = subprocess.run(command, capture_output=True, text=True, timeout=180, stdin=subprocess.DEVNULL, check=False)
    if check and done.returncode:
        raise RuntimeError(f"docker {args[0]} failed: {done.stderr.strip()}")
    return done.stdout.strip()


def sql(container: str, statement: str, *, check: bool = True) -> str:
    return docker("exec", container, "psql", "-U", "keycloak", "-d", "keycloak", "-Atqc", statement, check=check)


def wait_for(what: str, ready: Callable[[], bool], seconds: int = 90) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if ready():
            return
        time.sleep(1)
    raise RuntimeError(f"timed out after {seconds} s waiting for: {what}")


def expect(what: str, actual: str, wanted: str) -> None:
    if actual != wanted:
        raise RuntimeError(f"{what}: expected {wanted!r}, got {actual!r}")
    console.print(f"ok  {what}")


class Rehearsal:
    def __init__(self, image: str, secret_dir: Path) -> None:
        self.image = image
        self.prefix = f"pgstandby-{secrets.token_hex(3)}"
        self.secret_dir = secret_dir
        for name in ("primary", "replication"):
            (secret_dir / name).write_text(secrets.token_hex(16), encoding="utf-8")
            # Swarm secrets are readable by every user of the container; do not depend on the umask here either.
            (secret_dir / name).chmod(0o644)

    def _run(self, name: str, *extra: str) -> str:
        container = f"{self.prefix}-{name}"
        docker("volume", "create", container)
        # Explicit user: docker wrappers on build nodes may otherwise replace the image's default, and its entrypoint needs root.
        docker(
            "run", "-d", "--user", "root", "--name", container, "--network", self.prefix, "--memory", "256m", "--cpu-shares", "128",
            "-v", f"{container}:{DATA}", "-v", f"{self.secret_dir}:/run/secrets:ro", *extra,
        )  # fmt: skip
        return container

    def primary(self) -> str:
        name = self._run(
            "a", "-e", "POSTGRES_DB=keycloak", "-e", "POSTGRES_USER=keycloak",
            "-e", "POSTGRES_PASSWORD_FILE=/run/secrets/primary", self.image,
        )  # fmt: skip
        # The image starts a temporary server first; only the final one listens on TCP.
        ready = ("exec", name, "pg_isready", "-h", "127.0.0.1", "-U", "keycloak")
        wait_for("primary", lambda: "accepting" in docker(*ready, check=False))
        return name

    def standby(self, name: str, primary: str, slot: str) -> str:
        env = {
            "PGDATA": f"{DATA}/pgdata",
            "PRIMARY_HOST": primary,
            "PRIMARY_DB": "keycloak",
            "PRIMARY_SUPERUSER": "keycloak",
            "PRIMARY_PASSWORD_FILE": "/run/secrets/primary",
            "REPLICATION_USER": "keycloak_replicator",
            "REPLICATION_PASSWORD_FILE": "/run/secrets/replication",
            "REPLICATION_SLOT": slot,
            "MAX_SLOT_WAL_KEEP_SIZE": "1GB",
        }
        flags = [part for key, value in env.items() for part in ("-e", f"{key}={value}")]
        container = self._run(
            name, *flags, "-v", f"{ENTRYPOINT}:/standby.sh:ro", "--entrypoint", "/bin/bash", self.image, "/standby.sh"
        )
        wait_for(f"{name} follows", lambda: sql(container, "select pg_is_in_recovery()", check=False) == "t")
        return container

    def caught_up(self, primary: str) -> None:
        behind = "select count(*) from pg_stat_replication where replay_lsn = pg_current_wal_lsn()"
        wait_for("replay of all changes", lambda: sql(primary, behind) == "1")

    def run(self) -> None:
        docker("network", "create", self.prefix)
        a = self.primary()
        sql(a, "create table t as select generate_series(1, 1000) as n")
        b = self.standby("b", a, "keycloak_standby")
        expect("clone holds the rows", sql(b, "select count(*) from t"), "1000")
        rules = "select count(*) from pg_hba_file_rules where 'keycloak_replicator' = any(user_name)"
        expect("one replication rule on the primary", sql(a, rules), "1")
        expect("WAL limit on the primary", sql(a, "show max_slot_wal_keep_size"), "1GB")
        docker("restart", "-t", "30", b)
        wait_for("standby follows after a restart", lambda: sql(b, "select pg_is_in_recovery()", check=False) == "t")
        sql(a, "insert into t select generate_series(1001, 1500)")
        self.caught_up(a)

        docker("kill", "-s", "KILL", a)
        started = time.monotonic()
        expect("promotion", sql(b, "select pg_promote()"), "t")
        sql(b, "insert into t values (1501)")
        console.print(f"ok  writable {time.monotonic() - started:.1f} s after the promotion started")
        expect("no row lost", sql(b, "select count(*) from t"), "1501")
        docker("restart", "-t", "30", b)
        wait_for("promoted server", lambda: sql(b, "select 1", check=False) == "1")
        expect("a promoted server stays primary after a restart", sql(b, "select pg_is_in_recovery()"), "f")

        c = self.standby("c", b, "keycloak_db_rebuilt")
        self.caught_up(b)
        expect("the lost side is rebuilt from the new primary", sql(c, "select count(*) from t"), "1501")

    def show_logs(self) -> None:
        for name in ("a", "b", "c"):
            command = ["docker", "logs", "--tail", "15", f"{self.prefix}-{name}"]
            done = subprocess.run(command, capture_output=True, text=True, timeout=60, check=False)
            console.print(f"--- {name}\n{done.stdout}{done.stderr}", markup=False)

    def clean_up(self) -> None:
        for name in ("a", "b", "c"):
            docker("rm", "-f", f"{self.prefix}-{name}", check=False)
            docker("volume", "rm", f"{self.prefix}-{name}", check=False)
        docker("network", "rm", self.prefix, check=False)


def main(image: Annotated[str, typer.Option(help="Image of the production database")] = "postgres:17.7") -> None:
    # An outer time limit sends SIGTERM; leave through the finally block so that nothing stays behind.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    with tempfile.TemporaryDirectory() as directory:
        secret_dir = Path(directory)
        secret_dir.chmod(0o755)
        rehearsal = Rehearsal(image, secret_dir)
        try:
            rehearsal.run()
        except RuntimeError as error:
            console.print(f"FAILED  {error}", style="red", markup=False)
            rehearsal.show_logs()
            raise typer.Exit(1) from error
        finally:
            rehearsal.clean_up()
    console.print("Rehearsal passed")


if __name__ == "__main__":
    typer.run(main)
