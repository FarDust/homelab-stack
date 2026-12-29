"""Composition root: production adapters wired into the use cases."""

from __future__ import annotations

from datetime import UTC, datetime

from open_prs_feed.adapters.gh_cli import GhCliSource
from open_prs_feed.adapters.process import CommandRunner, SubprocessRunner
from open_prs_feed.adapters.service_images import GcloudRegistry, SwarmServiceImages
from open_prs_feed.adapters.sinks import LocalAtomicSink, SshAtomicSink
from open_prs_feed.application.publish import CollectSnapshot, PublishOpenPrs
from open_prs_feed.application.publish_service_images import PublishServiceImages
from open_prs_feed.config import Settings
from open_prs_feed.domain.errors import SourceUnavailableError
from open_prs_feed.domain.ports import AtomicSink


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(UTC)


def build_collect(settings: Settings, runner: CommandRunner | None = None) -> CollectSnapshot:
    runner = runner or SubprocessRunner()
    source = GhCliSource(runner, settings.gh_command, settings.limit, settings.gh_timeout_s, settings.min_owner_repos)
    return CollectSnapshot(source, SystemClock(), settings.repos, settings.allow_empty, settings.owners)


def build_sink(settings: Settings, runner: CommandRunner | None = None) -> AtomicSink:
    if settings.ssh_host is None:
        return LocalAtomicSink(settings.local_dir())
    return SshAtomicSink(
        runner or SubprocessRunner(),
        settings.ssh_command,
        settings.ssh_host,
        settings.remote_dir(),
        settings.ssh_timeout_s,
        settings.ssh_forced_command,
    )


def build_publish_service_images(settings: Settings, runner: CommandRunner | None = None) -> PublishServiceImages:
    if settings.swarm_manager is None:
        raise SourceUnavailableError("set OPEN_PRS_FEED_SWARM_MANAGER to read the service specs")
    runner = runner or SubprocessRunner()
    return PublishServiceImages(
        SwarmServiceImages(runner, settings.ssh_command, settings.swarm_manager, settings.ssh_timeout_s),
        GcloudRegistry(runner, settings.gcloud_command, settings.registry_timeout_s),
        settings.registry_repositories,
        SystemClock(),
        build_sink(settings, runner),
        settings.service_images_file,
    )


def build_publish(settings: Settings, runner: CommandRunner | None = None) -> PublishOpenPrs:
    runner = runner or SubprocessRunner()
    return PublishOpenPrs(
        build_collect(settings, runner), build_sink(settings, runner), settings.numbers_file, settings.detail_file
    )
