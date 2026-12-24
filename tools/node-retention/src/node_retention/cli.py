"""Typer entry point and composition root. Human output goes to stderr (Rich); `--json` keeps stdout clean."""

from __future__ import annotations

import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from node_retention.adapters.build_outputs import LocalBuildOutputs
from node_retention.adapters.docker_cli import DockerCli
from node_retention.adapters.git_custody import GitCustody
from node_retention.adapters.local import (
    JsonlLedger,
    LocalFileSystem,
    SystemClock,
)
from node_retention.adapters.lsof_scan import LsofCommand, UnverifiedNamespace
from node_retention.adapters.open_prs import OpenPrsFile
from node_retention.adapters.proc_processes import ProcProcesses
from node_retention.adapters.textfile import TextfilePublisher
from node_retention.adapters.tree_provenance import WalkTreeProvenance
from node_retention.application import guard_backoff, skip_summary
from node_retention.application.applying import Applier
from node_retention.application.handle_scan import HandleScanner, HandleStatus
from node_retention.application.metrics import CHECK_FILE, RUN_FILE, render_metrics, render_run_metrics
from node_retention.application.named_entries import plan_named_entries
from node_retention.application.planning import Planner, Ports
from node_retention.application.safety import protected_image_violations
from node_retention.config import Settings
from node_retention.domain.errors import NamedEntriesRefusedError
from node_retention.domain.models import Outcome, Plan
from node_retention.domain.ports import JobLedger

app = typer.Typer(help="Standing disk retention policy for CI/build worker nodes.", no_args_is_help=True)
err = Console(stderr=True)
JsonFlag = Annotated[bool, typer.Option("--json", help="Print the machine-readable result on stdout.")]


@app.command("inspect-handles")
def inspect_handles(path: Path) -> None:
    """Report observed handles or unknown; never authorize deletion by itself."""
    result = HandleScanner(LsofCommand(), UnverifiedNamespace()).inspect(path)
    sys.stdout.write(json.dumps({"status": result.status.value, "reason": result.reason}) + "\n")
    if result.status is not HandleStatus.CLEAR:
        raise typer.Exit(code=1 if result.status is HandleStatus.IN_USE else 2)


def _job_ledger(settings: Settings) -> JsonlLedger:
    return JsonlLedger(settings.ledger_path, malformed_tolerance_s=settings.ledger_malformed_tolerance_hours * 3600)


def _warn_skipped_rows(ledger: JobLedger) -> None:
    if ledger.skipped_lines:
        err.print(
            f"[yellow]job ledger: skipped {len(ledger.skipped_lines)} malformed row(s) older than the tolerance, "
            f"lines {ledger.skipped_lines[:10]}[/]"
        )


def _ports(settings: Settings) -> Ports:
    clock = SystemClock()
    return Ports(
        fs=LocalFileSystem(),
        procs=ProcProcesses(),
        docker=DockerCli(settings.textfile_helper_image),
        clock=clock,
        jobs=_job_ledger(settings),
        prs=OpenPrsFile(settings.open_prs_file, settings.open_prs_max_age_hours * 3600, clock),
        custody=GitCustody(),
        provenance=WalkTreeProvenance(),
        outputs=LocalBuildOutputs(),
    )


def _settings() -> Settings:
    return Settings()  # type: ignore[call-arg]  # required fields come from NODE_RETENTION_* variables


def _gib(n: int) -> str:
    return f"{n / 1024**3:.2f} GiB"


def _render(plan: Plan) -> None:
    err.print(
        f"[bold]{plan.host}[/] root free {_gib(plan.root_free_bytes)} (floor {_gib(plan.root_floor_bytes)}), "
        f"tool-cache use {_gib(plan.budget_used_bytes)} of {_gib(plan.budget_bytes)}"
    )
    table = Table("category", "size", "age h", "path", "reason")
    for c in plan.candidates:
        table.add_row(c.category.value, _gib(c.size_bytes), f"{c.age_seconds / 3600:.0f}", c.path, c.reason)
    err.print(table)
    # Full paths outside the table, which truncates them: the journal holds the plan before anything is removed.
    for c in plan.candidates:
        if c.action == "prune_build_output":
            err.print(
                f"build output plan: {_gib(c.size_bytes)} remove {', '.join(c.removals)}; "
                f"keep {', '.join(c.kept) or 'nothing'}",
                markup=False,
                highlight=False,
                soft_wrap=True,
            )
    for notice in plan.owner_notices:
        err.print(
            f"[yellow]owner notice: {notice.path} ({_gib(notice.size_bytes)}, owner {notice.owner}, jobs "
            f"{', '.join(notice.jobs)}): {notice.reason}[/]"
        )
    for line in plan.protected_image_violations:
        err.print(f"[bold red]image guard failed, image prune refused: {line}[/]")
    err.print(
        f"[bold]plan frees up to {_gib(plan.total_bytes)}[/] in {len(plan.candidates)} entries "
        f"({_gib(plan.root_reclaimable_bytes)} on the floor's filesystem); {len(plan.skipped)} skipped"
    )
    summary = skip_summary.summarize(plan.skipped)
    for group in summary.groups:
        err.print(
            f"  skipped {group.count} ({_gib(group.size_bytes)}): {escape(group.reason)} "
            f"[dim](e.g. {escape(group.example)})[/]",
            highlight=False,
        )
    if summary.more_groups:
        err.print(f"  ... {summary.more_groups} more groups ({summary.more_entries} entries)", highlight=False)
    if plan.floor_step_days is not None:
        err.print(f"[yellow]root floor step-down used, smallest age gate {plan.floor_step_days:g} days[/]")
    if plan.floor_unmet_reason:
        err.print(f"[bold red]floor stays violated: {plan.floor_unmet_reason}[/]")


@app.command()
def plan(as_json: JsonFlag = False) -> None:
    """Dry run: print what the policy would delete. Nothing is changed."""
    settings = _settings()
    result = Planner(settings, _ports(settings)).build()
    _render(result)
    if as_json:
        sys.stdout.write(result.model_dump_json(indent=2) + "\n")
    if result.protected_image_violations:
        raise typer.Exit(code=1)


def _shm_gc(settings: Settings, *, dry_run: bool, as_json: bool) -> None:
    ports = _ports(settings)
    result = Planner(settings, ports).build_shm()
    _warn_skipped_rows(ports.jobs)
    _render(result)
    if dry_run:
        err.print("[bold]dry run: nothing removed[/]")
        if as_json:
            sys.stdout.write(result.model_dump_json(indent=2) + "\n")
        return
    if not result.candidates:
        return
    publisher = TextfilePublisher(settings.textfile_dir, settings.textfile_helper_image)
    run_id = f"{datetime.now(UTC):%Y%m%dT%H%M%SZ}-{os.getpid()}"
    applier = Applier(settings, ports, JsonlLedger(settings.ledger_path), publisher)
    manifest = applier.apply(result, run_id, os.getpid(), what="retention-shm-gc")
    err.print(f"freed {_gib(manifest.freed_bytes)} of tmpfs; manifest {applier.manifest_path(run_id)}")
    if as_json:
        sys.stdout.write(manifest.model_dump_json(indent=2) + "\n")
    if any(e.outcome and e.outcome.value == "failed" for e in manifest.entries):
        raise typer.Exit(code=1)


@app.command()
def shm_gc(
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Print what would be removed; remove nothing.")] = False,
    as_json: JsonFlag = False,
) -> None:
    """Collect idle tmpfs job trees (/dev/shm/agent-jobs): idle time, lane activity, 24 h ceiling and size cap."""
    _shm_gc(_settings(), dry_run=dry_run, as_json=as_json)


@app.command("remove-entries")
def remove_entries(
    root: Annotated[Path, typer.Option("--root", help="Directory that directly holds every named entry.")],
    names_file: Annotated[Path, typer.Option("--names-file", exists=True, dir_okay=False, help="One name per line.")],
    reason: Annotated[str, typer.Option("--reason", help="Who asked for it and why the entries can go.")],
    accept: Annotated[
        list[str] | None,
        typer.Option("--accept-unpreserved", help="NAME=why: this entry may go although it holds unpreserved Git work."),
    ] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Check the list and print it; remove nothing.")] = False,
    as_json: JsonFlag = False,
) -> None:
    """Remove exactly the named entries of one directory, with a manifest. Any doubt about the list changes nothing."""
    settings = _settings()
    ports = _ports(settings)
    try:
        text = names_file.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        err.print(f"[bold red]refused: {escape(str(names_file))} is not UTF-8: {exc}[/]", soft_wrap=True)
        raise typer.Exit(code=2) from None
    names = [line for line in text.split("\n") if line]  # read_text already turned CRLF into LF
    accepted = dict((*item.split("=", 1), "")[:2] for item in accept or [])
    try:
        result = plan_named_entries(settings, ports, root.as_posix(), names, reason=reason, accepted=accepted)
    except NamedEntriesRefusedError as exc:
        for problem in exc.problems:
            err.print(f"[bold red]refused: {escape(problem)}[/]", soft_wrap=True)
        raise typer.Exit(code=2) from None
    _render(result)
    for busy in result.skipped:
        err.print(f"[bold red]kept {escape(busy.path)}: {escape(busy.reason)}[/]", soft_wrap=True)
    if dry_run:
        err.print("[bold]dry run: nothing removed[/]")
        raise typer.Exit(code=1 if result.skipped else 0)
    run_id = f"{datetime.now(UTC):%Y%m%dT%H%M%SZ}-{os.getpid()}"
    publisher = TextfilePublisher(settings.textfile_dir, settings.textfile_helper_image)
    applier = Applier(settings, ports, JsonlLedger(settings.ledger_path), publisher)
    manifest = applier.apply(result, run_id, os.getpid(), what="retention-named-entries")
    kept = [e for e in manifest.entries if e.outcome is not Outcome.DELETED]
    for entry in kept:
        err.print(f"[bold red]kept {escape(entry.candidate.path)}: {entry.outcome}: {escape(entry.detail)}[/]", soft_wrap=True)
    err.print(
        f"removed {len(manifest.entries) - len(kept)} of {len(names)}, freed {_gib(manifest.freed_bytes)}; root free "
        f"{_gib(manifest.root_free_before)} -> {_gib(manifest.root_free_after or 0)}; manifest {applier.manifest_path(run_id)}"
    )
    if as_json:
        sys.stdout.write(manifest.model_dump_json(indent=2) + "\n")
    if kept or result.skipped:
        raise typer.Exit(code=1)


@app.command()
def verify_images() -> None:
    """Exit 1 naming each protected image that is missing or has another id; for scripts that prune images."""
    settings = _settings()
    found = protected_image_violations(settings, _ports(settings).docker)
    for line in found:
        err.print(f"[bold red]{line}[/]")
    if found:
        raise typer.Exit(code=1)
    err.print(f"{len(settings.protected_image_refs)} protected image(s) intact")


@app.command()
def apply(as_json: JsonFlag = False) -> None:
    """Plan, write the manifest, delete, record the run in the ledger and publish metrics."""
    _apply(_settings(), as_json=as_json)


def _apply(settings: Settings, *, as_json: bool) -> None:
    ports = _ports(settings)
    publisher = TextfilePublisher(settings.textfile_dir, settings.textfile_helper_image)
    try:
        result = Planner(settings, ports).build()
        _render(result)
        run_id = f"{datetime.now(UTC):%Y%m%dT%H%M%SZ}-{os.getpid()}"
        applier = Applier(settings, ports, JsonlLedger(settings.ledger_path), publisher)
        manifest = applier.apply(result, run_id, os.getpid())
        if manifest.root_free_after is not None:
            guard_backoff.record(
                settings,
                reclaimable=result.root_reclaimable_bytes,
                free_after=manifest.root_free_after,
                now=ports.clock.now(),
                # A failed entry keeps its nonzero exit below but does not restart the scans: one that could move the
                # floor is already in `reclaimable`. See docs/adr/node_disk_retention_adr.md, "Repeated scans (0.16.2)".
                failed=bool(manifest.protected_image_violations),
            )
    except Exception:
        # A run that aborts (unreadable ledger, df or docker failure) is a failed run: the alert must see it.
        publisher.publish(
            RUN_FILE, render_run_metrics(settings, now=ports.clock.now(), freed_bytes=0, success=False, planned_bytes=0)
        )
        raise
    err.print(
        f"freed {_gib(manifest.freed_bytes)}; root free {_gib(manifest.root_free_before)} -> {_gib(manifest.root_free_after or 0)}; "
        f"manifest {applier.manifest_path(run_id)}"
    )
    if as_json:
        sys.stdout.write(manifest.model_dump_json(indent=2) + "\n")
    for line in manifest.protected_image_violations:
        err.print(f"[bold red]image guard failed: {line}[/]")
    if manifest.protected_image_violations or any(e.outcome and e.outcome.value == "failed" for e in manifest.entries):
        raise typer.Exit(code=1)


@app.command()
def guard(as_json: JsonFlag = False) -> None:
    """Publish the free-space metric; run `apply` when the root filesystem is under its floor."""
    settings = _settings()
    ports = _ports(settings)
    free = ports.fs.free_bytes(settings.root_mount.as_posix())
    publisher = TextfilePublisher(settings.textfile_dir, settings.textfile_helper_image)
    publisher.publish(CHECK_FILE, render_metrics(settings, free_bytes=free, now=ports.clock.now()))
    # tmpfs is RAM: it is collected on every guard run (10 minutes), not only when `/` is under its floor.
    shm_failed = False
    try:
        _shm_gc(settings, dry_run=False, as_json=False)
    except Exception as exc:
        shm_failed = True
        err.print(f"[bold red]shm-gc failed: {type(exc).__name__}: {exc}[/]")
    if free >= settings.floor_bytes:
        err.print(f"root free {_gib(free)} is above the floor {_gib(settings.floor_bytes)}; nothing to do")
        if as_json:
            sys.stdout.write('{"action": "none"}\n')
    elif held := guard_backoff.holds_back(settings, free=free, now=ports.clock.now()):
        err.print(f"[yellow]root free {_gib(free)} is under the floor {_gib(settings.floor_bytes)}; {held}[/]")
        if as_json:
            sys.stdout.write('{"action": "backoff"}\n')
    else:
        err.print(f"[yellow]root free {_gib(free)} is under the floor {_gib(settings.floor_bytes)}; pruning[/]")
        _apply(settings, as_json=as_json)
    if shm_failed:
        raise typer.Exit(code=1)
