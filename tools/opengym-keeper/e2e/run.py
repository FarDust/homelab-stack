#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["typer", "rich", "opengym-testkit"]
#
# [tool.uv.sources]
# opengym-testkit = { path = "../../opengym-testkit", editable = true }
# ///
"""End-to-end proof of the openGym images: sign-in, a workout, restart, copies, damage, restore on a second volume.

Runs on a node with Docker, with invented people and random secrets, and removes everything it created, found by
the label of this run. Run it for every upgrade of openGym, restic, RustFS or the keeper. Exit code 1 means that at least
one check failed.
"""

import json
import re
import time

import typer
from browser import Person
from cluster import Rig, wait_for
from opengym_testkit.ownership import docker
from rich.console import Console

console = Console(soft_wrap=True)
WORKOUT = {
    "id": "w-1",
    "d": "2026-12-29",
    "name": "Invented push day",
    "ex": [{"id": "bench", "sets": [{"w": 60, "r": 8}]}],
}


class Checks:
    def __init__(self) -> None:
        self.failed: list[str] = []
        self.facts: dict[str, object] = {}

    def that(self, what: str, ok: object, detail: object = "") -> None:
        console.print(f"{'PASS' if ok else 'FAIL'}  {what}  {detail}", markup=False, highlight=False)
        if not ok:
            self.failed.append(what)


def metric(rig: Rig, name: str) -> float:
    page = docker("exec", rig.name("api"), "wget", "-qO-", "http://127.0.0.1:9464/metrics")
    return float(re.search(rf"^opengym_keeper_{name} (\S+)$", page, re.M)[1])


def report(rig: Rig, epoch: int) -> dict:
    return json.loads(rig.keeper("report", "job", epoch, "report").splitlines()[-1])


def start(rig: Rig, volume: str, epoch: int, env: dict[str, str] | None = None) -> None:
    rig.keeper("api", volume, epoch, "run", env=env, detach=True)


def healthy(rig: Rig) -> bool:
    return Person(rig.origin).call("GET", "/api/health")[0] == 200


def refuses(
    rig: Rig, checks: Checks, what: str, volume: str, epoch: int, reason: str, env: dict[str, str] | None = None
) -> None:
    rig.keeper("refused", volume, epoch, "run", env=env, detach=True)
    code, log = rig.exit_code("refused"), rig.logs("refused")
    checks.that(what, code != 0 and reason in log, f"exit {code}")
    rig.remove("refused")


def sign_in_and_train(rig: Rig, checks: Checks) -> Person:
    status, config = Person(rig.origin).call("GET", "/api/config")
    closed = config.get("invite_only") and not config.get("allow_guest") and config.get("oidc", {}).get("only")
    checks.that("the public settings show Keycloak only, invite only, no guests", status == 200 and closed, config)
    person = Person(rig.origin)
    landed = person.sign_in("lifter", rig.user_password)
    status, me = person.call("GET", "/api/me")
    checks.that(
        "a member signs in through Keycloak and gets a profile", status == 200 and "oidc-error" not in landed, landed
    )
    checks.that("the admin group makes the member an admin", (me.get("user") or me).get("admin") is True)
    outsider = Person(rig.origin)
    landed = outsider.sign_in("outsider", rig.user_password)
    refused = "oidc-error=group" in landed and outsider.call("GET", "/api/me")[0] == 401
    checks.that("a Keycloak user outside the group is refused", refused, landed)
    for path in ("/api/register/options", "/api/register/password"):
        status, _ = Person(rig.origin).call("POST", path, {"name": "Stranger", "password": "long-enough-password"})
        checks.that(f"sign-up without Keycloak is refused: {path}", status in (403, 404), status)
    status, saved = person.call("PUT", "/api/data", {"state": {"workouts": [WORKOUT], "routines": []}, "baseRev": 0})
    checks.that("a workout is logged", status == 200, saved)
    return person


def workouts(person: Person) -> list:
    status, body = person.call("GET", "/api/data")
    return (body.get("state") or {}).get("workouts", []) if status == 200 else [status]


def scenario(rig: Rig, checks: Checks) -> None:
    facts = checks.facts
    checks.that("the bucket key cannot delete a copy", rig.bootstrap_bucket().splitlines()[-1].startswith("PROVED"))
    wait_for("Keycloak", lambda: Person(rig.issuer).call("GET", "/.well-known/openid-configuration")[0] == 200, 300)
    refuses(rig, checks, "an empty volume is refused", "node-a", 1, "no instance marker")
    rig.keeper("job", "node-a", 1, "init")
    refuses(
        rig, checks, "a wrong sign-in setting stops openGym", "node-a", 1, "sign-up is not closed", {"OIDC_ISSUER": ""}
    )

    began = time.monotonic()
    start(rig, "node-a", 1)
    wait_for("openGym", lambda: healthy(rig))
    facts["start_seconds"] = round(time.monotonic() - began, 1)
    checks.that(
        "the container health command passes", docker("exec", rig.name("api"), "opengym-keeper", "health") == ""
    )
    names = "for p in /proc/[0-9]*; do [ \"$(readlink $p/exe)\" = \"$(which node)\" ] && tr '\\0' '\\n' <$p/environ; done | cut -d= -f1"
    environment = docker("exec", rig.name("api"), "sh", "-c", names)
    leaked = [n for n in environment.split() if n.startswith(("KEEPER_", "RESTIC_", "AWS_"))]
    checks.that("openGym gets no backup setting", "DATA_DIR" in environment.split() and not leaked, leaked)
    person = sign_in_and_train(rig, checks)

    saved = time.time()
    wait_for(
        "the copy of the workout",
        lambda: metric(rig, "last_verified_copy_timestamp_seconds") >= saved + 1 and metric(rig, "users") == 1,
        150,
    )
    facts["workout_to_copy_seconds"] = round(time.time() - saved, 1)
    checks.that(
        "the workout reaches the store in under 2 minutes",
        facts["workout_to_copy_seconds"] < 120,
        facts["workout_to_copy_seconds"],
    )
    facts["memory"] = docker(
        "stats", "--no-stream", "--format", "{{.Name}} {{.MemUsage}}", rig.name("api"), rig.name("web")
    ).splitlines()

    refuses(rig, checks, "a second writer on the same volume is refused", "node-a", 1, "another process already uses")
    code, facts["stop_seconds"] = rig.stop("api")
    checks.that("a stop makes a good last copy", code == 0 and "verified final" in rig.logs("api"), f"exit {code}")
    docker("start", rig.name("api"))
    wait_for("openGym after the restart", lambda: healthy(rig))
    checks.that("after a restart the session and the workout are still there", workouts(person) == [WORKOUT])

    docker("kill", rig.name("api"))
    docker("start", rig.name("api"))
    wait_for("openGym after a kill", lambda: healthy(rig))
    checks.that("after a kill the session and the workout are still there", workouts(person) == [WORKOUT])

    store_outage(rig, checks, person)
    lost_workouts(rig, checks, person)
    damage(rig, checks, person)
    move(rig, checks, person)


def store_outage(rig: Rig, checks: Checks, person: Person) -> None:
    docker("stop", rig.name("rustfs"))
    second = {**WORKOUT, "id": "w-2", "name": "Invented pull day"}
    revision = person.call("GET", "/api/data/rev")[1].get("rev")
    status, _ = person.call(
        "PUT", "/api/data", {"state": {"workouts": [WORKOUT, second], "routines": []}, "baseRev": revision}
    )
    checks.that("openGym keeps working while the store is down", status == 200, status)
    code, _ = rig.stop("api")
    checks.that("a stop without the store reports the missing last copy", code == 75, f"exit {code}")
    failures = rig.logs("api").count("copy failed")  # Docker keeps the log of the stopped process
    docker("start", rig.name("api"))
    wait_for("openGym without the store", lambda: healthy(rig))
    wait_for("the failed copy", lambda: rig.logs("api").count("copy failed") > failures, 150)
    checks.that("openGym starts without the store and the metric shows it", metric(rig, "last_copy_ok") == 0)
    before = time.time()
    docker("start", rig.name("rustfs"))
    wait_for("the copy after the outage", lambda: metric(rig, "last_verified_copy_timestamp_seconds") >= before, 240)
    checks.that("copies continue by themselves when the store is back", True, f"{time.time() - before:.0f} s")
    checks.facts["store_back_to_copy_seconds"] = round(time.time() - before, 1)


def lost_workouts(rig: Rig, checks: Checks, person: Person) -> None:
    """A profile whose workouts vanish while every remaining file is valid."""

    def shell(command: str) -> str:
        return docker("exec", rig.name("api"), "sh", "-c", command)

    good = report(rig, 1)["newest_verified"]
    state = shell("ls /state/data/state-*.json")
    shell(f"cp {state} /tmp/kept && rm {state}")
    wait_for("the report of the missing file", lambda: metric(rig, "data_suspect") == 1, 150)
    checks.that("a missing workout file is suspect", "is missing, it had 2 workouts" in rig.logs("api"))
    shell(f"printf '{{}}' > {state}")
    wait_for("the report of the empty file", lambda: "lists 0 workouts, it had 2" in rig.logs("api"), 150)
    checks.that("a valid but empty workout file is suspect", metric(rig, "data_suspect") == 1)
    checks.that("neither becomes the newest good copy", report(rig, 1)["newest_verified"] == good)
    docker("exec", rig.name("api"), "opengym-keeper", "accept")
    shell("echo '{}' >> /state/data/audit.log")  # openGym writes other files before the next copy
    wait_for("the accepted copy", lambda: metric(rig, "data_suspect") == 0, 150)
    checks.that("an acceptance survives other writes", report(rig, 1)["newest_verified"] != good)
    before = metric(rig, "last_verified_copy_timestamp_seconds")
    shell(f"cp /tmp/kept {state}")
    wait_for("the copy of the full file", lambda: metric(rig, "last_verified_copy_timestamp_seconds") > before, 150)
    checks.that("the workouts are back", len(workouts(person)) == 2)


def damage(rig: Rig, checks: Checks, person: Person) -> None:
    before = report(rig, 1)
    good = before["newest_verified"]
    state = docker("exec", rig.name("api"), "sh", "-c", "ls /state/data/state-*.json")
    docker("exec", rig.name("api"), "sh", "-c", f"cp {state} /tmp/good && head -c 40 /tmp/good > {state}")
    wait_for("the damage", lambda: metric(rig, "data_damaged") == 1, 150)
    after = report(rig, 1)
    checks.that("a damaged file is reported and never becomes the newest good copy", after["newest_verified"] == good)
    checks.that(
        "the damaged state is kept apart",
        after["snapshots"] > before["snapshots"]
        and re.search(r"snapshot \w+ damaged", rig.logs("api"))
        and "damaged: state-" in rig.logs("api"),
    )
    code, _ = rig.stop("api")
    checks.that("a stop with damaged data is not a clean stop", code == 75, f"exit {code}")
    # Recovery on the same node: the newest good copy as the next generation; the damaged files are kept aside.
    rig.keeper("job", "node-a", 2, "restore")
    rig.remove("api")
    start(rig, "node-a", 2)
    wait_for("openGym after the recovery", lambda: healthy(rig))
    names = [w["name"] for w in workouts(person)]
    checks.that(
        "recovery from damage brings back both workouts", names == ["Invented push day", "Invented pull day"], names
    )
    aside = docker("exec", rig.name("api"), "sh", "-c", "ls /state/aside")
    checks.that("the damaged files are kept aside", aside.startswith("before-epoch-2-"), aside)


def move(rig: Rig, checks: Checks, person: Person) -> None:
    before = workouts(person)
    began = time.monotonic()
    code, _ = rig.stop("api")
    rig.remove("api")
    restored = json.loads(rig.keeper("job", "node-b", 3, "restore", "--only-final").splitlines()[-1])
    checks.that(
        "the last copy is restored on a second volume",
        code == 0 and restored["restored"]["is_final"],
        restored["milliseconds"],
    )
    start(rig, "node-b", 3)
    wait_for("openGym on the second volume", lambda: healthy(rig))
    checks.facts["move_seconds"] = round(time.monotonic() - began, 1)
    checks.that(
        "the session and the workouts are there after the move", workouts(person) == before and len(before) == 2
    )
    wait_for(
        "the first copy of the new generation", lambda: (report(rig, 3)["newest_verified"] or {}).get("epoch") == 3, 60
    )
    refuses(rig, checks, "the old volume cannot start again", "node-a", 2, "replaced by a move")
    checks.that("the restore check matches every hash", restore_check(rig))


def restore_check(rig: Rig) -> bool:
    limit = 200  # the first check comes 120 s after the start
    wait_for("the restore check", lambda: metric(rig, "last_restore_check_timestamp_seconds") > 0, limit)
    return metric(rig, "restore_check_ok") == 1


def main(api_image: str, web_image: str, prefix: str = "ogt-e2e", keep: bool = False) -> None:
    rig, checks = Rig(prefix, api_image, web_image), Checks()
    try:
        rig.up()
        rig.resolve_names()
        scenario(rig, checks)
    except Exception as exc:  # every failure ends with the evidence and the cleanup
        checks.that("the scenario ran to its end", False, f"{type(exc).__name__}: {exc}")
        for name in ("api", "refused", "keycloak", "web", "rustfs"):
            console.print(f"--- {name}\n{rig.logs(name)[-2500:]}", markup=False, highlight=False)
    finally:
        if keep:
            console.print(f"kept, with the label {rig.owned.label}", markup=False, highlight=False)
        else:
            left = rig.down()
            checks.that("everything this run created is removed", not left, left or "")
    console.print_json(json.dumps(checks.facts))
    console.print(f"{len(checks.failed)} failed", markup=False)
    raise typer.Exit(1 if checks.failed else 0)


if __name__ == "__main__":
    typer.run(main)
