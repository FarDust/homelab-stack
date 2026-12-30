"""Operate the openGym instance, on the Swarm manager with the variables file loaded (docs/runbooks/opengym.md)."""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated

import typer
from rich.console import Console
from rich.markup import escape

from opengym_ops.adapters.clock import SystemClock
from opengym_ops.adapters.docker_cli import DockerCli
from opengym_ops.application.service import Ops, as_json
from opengym_ops.domain.errors import OpsError
from opengym_ops.settings import Settings

app = typer.Typer(add_completion=False, no_args_is_help=True, help=__doc__)
notes = Console(stderr=True, soft_wrap=True)


@contextmanager
def _ops() -> Iterator[Ops]:
    settings = Settings()
    try:
        yield Ops(DockerCli(settings), SystemClock(), settings, lambda text: notes.print(escape(text)))
    except OpsError as exc:
        notes.print(f"[red]FAILED[/red] {escape(str(exc))}")
        raise typer.Exit(1) from exc


@app.command("bootstrap-bucket")
def bootstrap_bucket() -> None:
    """Create the versioned bucket and its limited key, and prove that the key cannot delete a copy."""
    with _ops() as ops:
        typer.echo(ops.bootstrap_bucket())


@app.command()
def init() -> None:
    """Prepare the empty volume of a new instance. Refuses when the store already holds copies."""
    with _ops() as ops:
        ops.init()
        notes.print("The volume is ready; deploy the stack now.")


@app.command()
def status() -> None:
    """Show the newest copies in the store as JSON."""
    with _ops() as ops:
        typer.echo(as_json(ops.report()))


@app.command()
def restore(
    snapshot: Annotated[str | None, typer.Option(help="Id of a verified copy; without it, the newest one")] = None,
) -> None:
    """Replace damaged data on the current node with a good copy. The replaced files stay on the volume in aside/."""
    with _ops() as ops:
        typer.echo(as_json(ops.restore(snapshot)))


@app.command()
def move(
    to: Annotated[str, typer.Option(help="load.tier label of the target node, for example heavy")],
    source_is_off: Annotated[
        str | None,
        typer.Option(
            metavar="NODE",
            help="The old node, if it is down. First make sure that it is switched off: a node that Swarm cannot reach "
            "may still run openGym. Uses the newest copy instead of a last one",
        ),
    ] = None,
) -> None:
    """Move openGym and its data to another node, and print the time of each step."""
    with _ops() as ops:
        typer.echo(as_json(ops.move(to, source_off=source_is_off)))
