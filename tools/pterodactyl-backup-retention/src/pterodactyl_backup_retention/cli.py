"""Composition root and CLI: `pterodactyl-backup-retention run [--execute]`."""

from __future__ import annotations

from datetime import timedelta

import typer
from rich.console import Console
from rich.markup import escape

from pterodactyl_backup_retention.adapters.gcs import GcloudStore
from pterodactyl_backup_retention.adapters.metrics import TextfileMetrics
from pterodactyl_backup_retention.adapters.panel import PanelClient
from pterodactyl_backup_retention.adapters.trust_agent import fetch_client_key
from pterodactyl_backup_retention.application import RetentionService
from pterodactyl_backup_retention.domain import RetentionError
from pterodactyl_backup_retention.ports import PanelPort
from pterodactyl_backup_retention.settings import Settings

app = typer.Typer(add_completion=False, help=__doc__)
console = Console()


@app.callback()
def _root() -> None:
    """Retention for Pterodactyl backups stored in GCS."""


@app.command()
def run(
    keep: int = typer.Option(2, help="Complete GCS backups left in the Panel (a new backup adds one until the next hourly run)"),
    max_age_hours: int = typer.Option(30, help="Fail when the newest GCS backup is older than this"),
    execute: bool = typer.Option(False, "--execute", help="Archive and delete; the default is a dry run"),
) -> None:
    settings = Settings()  # type: ignore[call-arg]

    def connect_panel() -> PanelPort:
        key = fetch_client_key(
            token_url=settings.token_url,
            client_id=settings.client_id,
            client_secret_file=settings.client_secret_file,
            trust_agent_url=settings.trust_agent_url,
        )
        return PanelClient(settings.panel_url, settings.server_id, key)

    service = RetentionService(
        connect_panel,
        GcloudStore(settings.bucket, settings.server_uuid, settings.archive_prefix, settings.gcloud),
        TextfileMetrics(settings.metrics_path),
    )
    try:
        result = service.run(keep=keep, max_age=timedelta(hours=max_age_hours), execute=execute)
    except RetentionError as exc:
        console.print(f"[red]FAILED[/red] {escape(str(exc))}")
        raise typer.Exit(1) from exc
    plan = result.plan
    console.print(
        f"newest {plan.newest.uuid} completed {plan.newest.completed_at} "
        f"age {plan.newest_age} bytes {plan.newest.size_bytes}"
    )
    for uuid in result.pending:
        console.print(f"{'archived' if uuid in result.archived else 'would archive'} {uuid}")
    for victim in plan.delete:
        verb = "deleted from the Panel" if victim.uuid in result.deleted else "would delete from the Panel"
        console.print(f"{verb} {victim.uuid} {victim.created_at}")
    mode = "execute" if execute else "dry-run"
    console.print(f"remote kept {result.remote}, local backups {plan.local_count}, mode {mode}")
