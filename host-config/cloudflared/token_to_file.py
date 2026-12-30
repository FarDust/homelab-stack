#!/usr/bin/env python3
# requires-python = ">=3.12"
"""Move the tunnel token of a systemd `cloudflared` service from its command line to a file that only root can read.

Without `--apply` it only says what it would do. The token itself is never printed. Standard library only, because it runs on a
node before any tooling exists there; as decided in docs/adr/cloudflared_tunnel_token_secret_adr.md.
Run `--apply` over a connection that does not pass through the tunnel it restarts.
"""

from __future__ import annotations

import argparse
import os
import re
import signal
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

UNIT = Path("/etc/systemd/system/cloudflared.service")
TOKEN = Path("/etc/cloudflared/tunnel_token")
OPTION = re.compile(r"--token[ =](?P<token>[A-Za-z0-9_=-]+)(?=\s|$)")
NOTIFY = re.compile(r"^Type=notify\s*$", re.MULTILINE)

Systemctl = Callable[..., None]


class MoveError(RuntimeError):
    """The unit is not in the expected form, or the service did not come back."""


def systemctl(*args: str) -> None:
    subprocess.run(["systemctl", *args], check=True, timeout=120)


def write_private(path: Path, text: str) -> None:
    """Create or replace `path`, readable only by its owner from the first byte on."""
    partial = path.with_name(f"{path.name}.partial")
    partial.unlink(missing_ok=True)
    with os.fdopen(os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as stream:
        stream.write(text)
    partial.replace(path)


def plan(unit_text: str, token_file: Path) -> tuple[str, str]:
    """The unit that reads the file, and the token it has now."""
    found = OPTION.findall(unit_text)
    if len(found) != 1:
        raise MoveError(f"expected one --token option in the unit, found {len(found)}; nothing was changed")
    if not NOTIFY.search(unit_text):  # with another type a restart succeeds before the tunnel is connected
        raise MoveError("the unit is not Type=notify, so a failed start would go unnoticed; nothing was changed")
    return OPTION.sub(f"--token-file {token_file.as_posix()}", unit_text), found[0]


def interrupt(signum: int, _frame: object) -> None:
    raise KeyboardInterrupt(f"signal {signum}")


def restore(unit: Path, before: str, run: Systemctl) -> None:
    """Bring the old unit back. Nothing interrupts this part."""
    for name in ("SIGINT", "SIGTERM", "SIGHUP"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), signal.SIG_IGN)
    write_private(unit, before)
    try:
        run("daemon-reload")
        run("restart", "cloudflared")
    except (subprocess.SubprocessError, OSError) as error:
        raise MoveError(
            "the old unit is back on disk, but cloudflared did not restart: "
            "run `systemctl daemon-reload` and `systemctl restart cloudflared`"
        ) from error


def move(unit: Path, token_file: Path, run: Systemctl) -> Path:
    """Write the file, change the unit and restart. A failed or interrupted restart brings the old unit back. Returns the saved old unit."""
    before = unit.read_text(encoding="utf-8")
    after, token = plan(before, token_file)
    if token_file.exists() and token_file.read_text(encoding="utf-8").strip() != token:
        raise MoveError(f"{token_file} exists with other content; nothing was changed")
    token_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    write_private(token_file, token)
    saved = token_file.with_name("cloudflared.service.before")
    write_private(saved, before)
    try:
        write_private(unit, after)
        unit.chmod(0o644)
        run("daemon-reload")
        run("restart", "cloudflared")  # Type=notify: it returns once the tunnel is connected
        run("is-active", "--quiet", "cloudflared")
    except BaseException as error:  # an interruption must not leave a half-made change either
        restore(unit, before, run)
        raise MoveError("the change did not finish; the old unit is active again") from error
    return saved


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--apply", action="store_true", help="make the change; without it, only check")
    apply = parser.parse_args().apply
    try:
        if not apply:
            plan(UNIT.read_text(encoding="utf-8"), TOKEN)
            print(f"ready: the token would move to {TOKEN} and cloudflared would restart; run again with --apply")
            return 0
        for name in ("SIGTERM", "SIGHUP"):  # a closed terminal or a stop request also brings the old unit back
            signal.signal(getattr(signal, name), interrupt)
        saved = move(UNIT, TOKEN, systemctl)
    except (MoveError, OSError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    print(
        f"done: cloudflared reads {TOKEN}. The old unit is in {saved}; it still holds the token, so delete it after the check."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
