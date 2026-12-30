"""Typer entry point and composition root. Human output goes to stderr (Rich); `--json` keeps stdout clean."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

import typer
from pydantic import ValidationError
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from node_retention.adapters.build_outputs import LocalBuildOutputs
from node_retention.adapters.docker_cli import DockerCli
from node_retention.adapters.docker_engine import DockerEngineBuildCache
from node_retention.adapters.docker_tasks import DockerTasks
from node_retention.adapters.evidence_archive import TarEvidenceArchive
from node_retention.adapters.git_custody import GitCustody
from node_retention.adapters.handle_tree import LinuxTargetInventory
from node_retention.adapters.io_pressure import ProcIoPressure
from node_retention.adapters.local import (
    JsonlLedger,
    LocalFileSystem,
    SystemClock,
)
from node_retention.adapters.lsof_scan import LsofCommand
from node_retention.adapters.open_prs import OpenPrsFile
from node_retention.adapters.proc_processes import ProcProcesses
from node_retention.adapters.procfs.namespaces import LinuxNamespaces
from node_retention.adapters.procfs.references import ThreadReferences
from node_retention.adapters.service_images import ServiceImagesFile
from node_retention.adapters.textfile import TextfilePublisher
from node_retention.adapters.tree_contents import GzipTreeContents
from node_retention.adapters.tree_provenance import WalkTreeProvenance
from node_retention.application import guard_backoff, image_use, skip_summary
from node_retention.application.applying import Applier
from node_retention.application.handle_scan import HandleScanner, HandleStatus
from node_retention.application.kept_copies import KeptCopies, kept_for_owner
from node_retention.application.metrics import (
    CHECK_FILE,
    DOCKER_FILE,
    RUN_FILE,
    SHM_ATTEMPT_FILE,
    SHM_SUCCESS_FILE,
    render_docker_metrics,
    render_metrics,
    render_run_metrics,
    render_shm_attempt_metrics,
    render_shm_success_metrics,
)
from node_retention.application.namespaces import NamespaceInspector
from node_retention.application.planning import Planner, Ports
from node_retention.application.safety import protected_image_violations
from node_retention.config import Settings
from node_retention.domain.errors import ImageLookupError, MountScanError, ProtectedDataListError
from node_retention.domain.models import Plan
from node_retention.domain.ports import JobLedger
from node_retention.inspection_settings import InspectionSettings

app = typer.Typer(help="Standing disk retention policy for CI/build worker nodes.", no_args_is_help=True)
# Nothing was freed while root is under its floor; 1 stays "an entry or a check failed".
EXIT_FLOOR_UNMET = 3
err = Console(stderr=True)
JsonFlag = Annotated[bool, typer.Option("--json", help="Print the machine-readable result on stdout.")]


@app.command("inspect-handles")
def inspect_handles(
    path: Path,
    expected_pid_namespace: Annotated[str | None, typer.Option(
        help="PID namespace identity from trusted host context, such as pid:[123]. Missing scope stays UNKNOWN."
    )] = None,
) -> None:
    """Report observed handles or unknown; never authorize deletion by itself."""
    try:
        settings = InspectionSettings(**({"expected_pid_namespace": expected_pid_namespace}
                                          if expected_pid_namespace is not None else {}))
    except ValidationError as exc:
        raise typer.BadParameter("invalid inspection scope or observation bounds") from exc
    coverage = NamespaceInspector(
        LinuxTargetInventory(clock=time.monotonic, max_entries=settings.max_entries),
        LinuxNamespaces(ThreadReferences(clock=time.monotonic), clock=time.monotonic, max_threads=settings.max_threads),
        clock=time.monotonic, expected_pid_namespace=settings.expected_pid_namespace, budget_seconds=settings.budget_seconds,
    )
    result = HandleScanner(LsofCommand(), coverage).inspect(path)
    observation = None if result.namespace is None else {**result.namespace.model_dump(mode="json"),
                                                        "complete": result.namespace.complete}
    sys.stdout.write(json.dumps({"status": result.status.value, "reason": result.reason,
                                "lsof_references": [],
                                "lsof_details_withheld": bool(result.lsof_references),
                                "namespace_observation": observation}) + "\n")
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


def _show_list(settings: Settings) -> None:
    """Every log names the list in use. An empty `image_names` can be a choice, so it is said and not refused."""
    err.print(str(settings.protected_data_list), highlight=False, markup=False, soft_wrap=True)
    if not settings.protected_data.image_names:
        err.print("[bold yellow]the list of protected data names no image: no image is kept by name[/]")


def _ports(settings: Settings) -> Ports:
    _show_list(settings)
    clock = SystemClock()
    return Ports(
        fs=LocalFileSystem(settings.protected_data),
        procs=ProcProcesses(),
        docker=DockerCli(settings.textfile_helper_image, build_cache_reader=DockerEngineBuildCache().read),
        clock=clock,
        jobs=_job_ledger(settings),
        prs=OpenPrsFile(
            settings.open_prs_file, settings.open_prs_max_age_hours * 3600, clock, settings.open_prs_detail_path
        ),
        custody=GitCustody(),
        provenance=WalkTreeProvenance(),
        outputs=LocalBuildOutputs(settings.protected_data),
        services=ServiceImagesFile(settings.service_images_file, settings.service_images_max_age_hours * 3600, clock),
        pressure=ProcIoPressure(),
        tasks=DockerTasks(settings.textfile_helper_image, settings.stopped_task_log_service, settings.protected_data),
        contents=GzipTreeContents(settings.shm_evidence_dir, GitCustody()),
        evidence=TarEvidenceArchive(
            settings.shm_evidence_dir,
            settings.shm_evidence_globs,
            settings.shm_evidence_folders,
            settings.shm_evidence_max_mib * 1024**2,
        ),
    )


def _settings() -> Settings:
    return Settings()  # type: ignore[call-arg]  # required fields come from NODE_RETENTION_* variables


def _gib(n: int) -> str:
    return f"{n / 1024**3:.2f} GiB"


def _render(plan: Plan) -> None:
    cache_use = (
        f"root-side cache use {_gib(plan.budget_used_bytes)} (global budget not evaluated)"
        if plan.root_only
        else f"tool-cache use {_gib(plan.budget_used_bytes)} of {_gib(plan.budget_bytes)}"
    )
    err.print(
        f"[bold]{plan.host}[/] root free {_gib(plan.root_free_bytes)} (floor {_gib(plan.root_floor_bytes)}), "
        f"{cache_use}"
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


@app.command()
def kept() -> None:
    """Old entries that only the owner's list keeps, as JSON on stdout, for the owner to decide. Nothing is changed."""
    settings = _settings()
    result = Planner(settings, _ports(settings)).build(docker_data=False)
    rows = kept_for_owner(result.skipped)
    sys.stdout.write(KeptCopies(host=result.host, observed_ts=time.time(), copies=rows).model_dump_json(indent=2) + "\n")


def _fail_if_futile(settings: Settings, *, root_free: int, freed: int) -> None:
    """A run that freed nothing while root is under its floor did not do its job, so it must not look successful."""
    if freed > 0 or root_free >= settings.floor_bytes:
        return
    err.print(
        f"[bold red]nothing was freed for {settings.root_mount.as_posix()} and it is still under its floor: "
        f"{_gib(root_free)} of {_gib(settings.floor_bytes)}; see the skipped reasons[/]"
    )
    raise typer.Exit(code=EXIT_FLOOR_UNMET)


def _publish_failed_run(settings: Settings, publisher: TextfilePublisher) -> None:
    publisher.publish(
        RUN_FILE,
        render_run_metrics(settings, now=SystemClock().now(), freed_bytes=0, success=False, planned_bytes=0),
    )


def _shm_gc(settings: Settings, *, dry_run: bool, as_json: bool) -> None:
    publisher = TextfilePublisher(settings.textfile_dir, settings.textfile_helper_image)
    try:
        ports = _ports(settings)
        freed = _collect_shm(settings, ports, publisher, dry_run=dry_run, as_json=as_json)
    except Exception:
        if not dry_run:
            publisher.publish(
                SHM_ATTEMPT_FILE, render_shm_attempt_metrics(settings, now=SystemClock().now(), success=False)
            )
        raise
    if not dry_run:
        publisher.publish(
            SHM_ATTEMPT_FILE, render_shm_attempt_metrics(settings, now=ports.clock.now(), success=True)
        )
        # The metric above says that the collector itself works; the exit code says that the node is not helped.
        _fail_if_futile(settings, root_free=ports.fs.free_bytes(settings.root_mount.as_posix()), freed=freed)


def _collect_shm(settings: Settings, ports: Ports, publisher: TextfilePublisher, *, dry_run: bool, as_json: bool) -> int:
    """Bytes freed."""
    result = Planner(settings, ports).build_shm()
    _warn_skipped_rows(ports.jobs)
    _render(result)
    if dry_run:
        err.print("[bold]dry run: nothing removed[/]")
        if as_json:
            sys.stdout.write(result.model_dump_json(indent=2) + "\n")
        return 0
    if not result.candidates:
        publisher.publish(SHM_SUCCESS_FILE, render_shm_success_metrics(settings, now=ports.clock.now()))
        return 0
    run_id = f"{datetime.now(UTC):%Y%m%dT%H%M%SZ}-{os.getpid()}"
    applier = Applier(settings, ports, JsonlLedger(settings.ledger_path), publisher)
    manifest = applier.apply(result, run_id, os.getpid(), what="retention-shm-gc")
    err.print(f"freed {_gib(manifest.freed_bytes)} of tmpfs; manifest {applier.manifest_path(run_id)}")
    if as_json:
        sys.stdout.write(manifest.model_dump_json(indent=2) + "\n")
    if manifest.protected_image_violations or any(e.outcome and e.outcome.value == "failed" for e in manifest.entries):
        raise typer.Exit(code=1)
    # Independent of root checks/full apply; see docs/adr/node_disk_retention_adr.md.
    publisher.publish(SHM_SUCCESS_FILE, render_shm_success_metrics(settings, now=ports.clock.now()))
    return manifest.freed_bytes


@app.command()
def shm_gc(
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Print what would be removed; remove nothing.")] = False,
    as_json: JsonFlag = False,
) -> None:
    """Collect idle tmpfs job trees (/dev/shm/agent-jobs): idle time, lane activity, 24 h ceiling and size cap."""
    _shm_gc(_settings(), dry_run=dry_run, as_json=as_json)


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


def _apply(settings: Settings, *, as_json: bool, root_only: bool = False) -> None:
    publisher = TextfilePublisher(settings.textfile_dir, settings.textfile_helper_image)
    try:
        ports = _ports(settings)
        result = Planner(settings, ports).build(root_only=root_only)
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
        _publish_failed_run(settings, publisher)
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
    # Only root counts here: tmpfs and Docker's own disk do not help the floor.
    after = manifest.root_free_after or 0
    _fail_if_futile(settings, root_free=after, freed=after - manifest.root_free_before)


def _images_ok(settings: Settings, ports: Ports) -> bool:
    """The published `verify-images` answer. A failed lookup is not ok: other prunes on the node wait for a clean one."""
    try:
        found = protected_image_violations(settings, ports.docker)
    except ImageLookupError as exc:
        err.print(f"[bold red]image guard unknown: {exc}[/]")
        return False
    for line in found:
        err.print(f"[bold red]image guard failed: {line}[/]")
    return not found


def _watch_docker(settings: Settings, ports: Ports, publisher: TextfilePublisher) -> bool:
    """Publish Docker's disk use and note the images under containers now; False when Docker cannot answer."""
    try:
        used = ports.fs.used_percent(ports.docker.data_root())
        # With the rule off the feed is not needed, so its absence is not a fault.
        feed_ok = not settings.image_unused_enabled or ports.services.service_images() is not None
        publisher.publish(DOCKER_FILE, render_docker_metrics(settings, used_percent=used, feed_ok=feed_ok))
        if settings.image_unused_enabled:
            image_use.record(settings, ports.docker.container_image_ids(), ports.clock.now())
    except (ImageLookupError, MountScanError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
        err.print(f"[bold red]docker watch failed: {type(exc).__name__}: {exc}[/]")
        return False
    return True


@app.command()
def guard(
    as_json: JsonFlag = False,
    collect_shm: Annotated[
        bool,
        typer.Option(
            "--collect-shm/--no-collect-shm",
            help="Collect tmpfs here; disable only when the dedicated shm-gc schedule is verified.",
        ),
    ] = True,
) -> None:
    """Publish the free-space metric; collect root-backed paths when root is under its floor."""
    settings = _settings()
    publisher = TextfilePublisher(settings.textfile_dir, settings.textfile_helper_image)
    try:
        ports = _ports(settings)
    except ProtectedDataListError:
        _publish_failed_run(settings, publisher)
        raise
    free = ports.fs.free_bytes(settings.root_mount.as_posix())
    publisher.publish(
        CHECK_FILE,
        render_metrics(settings, free_bytes=free, now=ports.clock.now(), images_ok=_images_ok(settings, ports)),
    )
    docker_ok = _watch_docker(settings, ports, publisher)
    # Scheduled deployments use the dedicated collector; preserve manual CLI behavior.
    # See docs/adr/node_disk_retention_adr.md, "Single scheduled tmpfs collector".
    shm_failed = False
    if collect_shm:
        try:
            _shm_gc(settings, dry_run=False, as_json=False)
        except typer.Exit as exc:
            # A tmpfs run that freed nothing is judged with the root run below.
            if exc.exit_code != EXIT_FLOOR_UNMET:
                shm_failed = True
                err.print("[bold red]shm-gc failed: an entry failed, see its manifest[/]")
        except Exception as exc:
            shm_failed = True
            err.print(f"[bold red]shm-gc failed: {type(exc).__name__}: {exc}[/]")
    held: str | None = None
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
        try:
            _apply(settings, as_json=as_json, root_only=True)
        except typer.Exit:
            # A failed check above is the more serious answer: it must not be hidden by "nothing freed".
            if shm_failed or not docker_ok:
                raise typer.Exit(code=1) from None
            raise
    if shm_failed or not docker_ok:
        raise typer.Exit(code=1)
    if held is not None:
        _fail_if_futile(settings, root_free=free, freed=0)
