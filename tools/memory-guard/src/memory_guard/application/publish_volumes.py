"""Publish fixed-volume free space into the running WSL guest for node-exporter
(docs/adr/memory_guard_adr.md, addendum 2026-12-02, 0.6.0)."""

from __future__ import annotations

from collections.abc import Mapping

from memory_guard.domain.ports import Clock, DistroStatus, TextfileWriter, VolumeProbe
from memory_guard.domain.volumes import VolumesOutcome, VolumesStatus, render_volumes_textfile


class PublishVolumes:
    def __init__(
        self,
        enabled: bool,
        probe: VolumeProbe,
        distro: DistroStatus,
        writer: TextfileWriter,
        clock: Clock,
        host_label: str,
        roles: Mapping[str, str],
        default_role: str,
    ) -> None:
        self._enabled, self._probe, self._distro, self._writer = enabled, probe, distro, writer
        self._clock, self._host_label = clock, host_label
        self._roles, self._default_role = dict(roles), default_role

    def __call__(self) -> VolumesOutcome:
        if not self._enabled:
            return VolumesOutcome(VolumesStatus.DISABLED)
        # Never start WSL; a stale sample timestamp keeps the alert rule from firing on old values.
        if not self._distro.is_running():
            return VolumesOutcome(VolumesStatus.DISTRO_NOT_RUNNING)
        scan = self._probe.scan()
        text = render_volumes_textfile(
            scan, self._roles, self._default_role, self._host_label, self._clock.now().timestamp()
        )
        self._writer.write(text)
        return VolumesOutcome(VolumesStatus.PUBLISHED, scan)
