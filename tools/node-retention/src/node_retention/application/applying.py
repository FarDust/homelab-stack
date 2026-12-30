"""Apply a plan: write the manifest first, then delete with a last-moment safety re-check."""

from __future__ import annotations

import os
from datetime import UTC, datetime
from functools import partial
from hashlib import sha256
from pathlib import Path

from node_retention.application import image_use
from node_retention.application.build_outputs import prune_build_output
from node_retention.application.cache_marker import read_cache_marker
from node_retention.application.metrics import (
    APPLY_FILE,
    CHECK_FILE,
    RUN_FILE,
    render_apply_metrics,
    render_metrics,
    render_run_metrics,
)
from node_retention.application.planning_types import Ports
from node_retention.application.releases import why_kept
from node_retention.application.safety import protected_image_violations, running_jobs, unsafe_reason
from node_retention.application.stopped_tasks import still_replaced
from node_retention.application.tree_owner import owners_and_jobs
from node_retention.config import Settings
from node_retention.domain.errors import (
    EvidenceNotSavedError,
    ImageLookupError,
    IncompleteTreeError,
    PartialPruneError,
    SourceCustodyUnknownError,
    TreeChangedError,
)
from node_retention.domain.images import ImageRecord, named_in
from node_retention.domain.models import (
    DOCKER_ACTIONS,
    Candidate,
    Category,
    Manifest,
    ManifestEntry,
    Outcome,
    Plan,
    TreeStats,
)
from node_retention.domain.ports import Ledger, Publisher
from node_retention.domain.rules import in_use, is_within, job_lanes, unfinished_job_texts
from node_retention.domain.tree_record import TreeRecord


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


_MAX_IMAGE_FAILURES = 2


class Applier:
    def __init__(self, settings: Settings, ports: Ports, ledger: Ledger, publisher: Publisher) -> None:
        self._s = settings
        self._p = ports
        self._ledger = ledger
        self._image_failures = 0
        self._pub = publisher
        self._what = "retention-apply"

    def manifest_path(self, run_id: str) -> Path:
        return self._s.state_dir / f"manifest-{run_id}.json"

    def apply(self, plan: Plan, run_id: str, pid: int, what: str = "retention-apply") -> Manifest:
        s, p = self._s, self._p
        self._what = what
        manifest = Manifest(
            host=s.host,
            run_id=run_id,
            started_at=p.clock.now(),
            root_free_before=p.fs.free_bytes(s.root_mount.as_posix()),
            root_only=plan.root_only,
            entries=[
                ManifestEntry(
                    candidate=c,
                    image_removal_ref=(
                        f"node-retention-staged:{sha256(f'{run_id}:{c.image_id}'.encode()).hexdigest()}"
                        if c.action == "docker_image_prune" and c.image_id is not None
                        else None
                    ),
                )
                for c in plan.candidates
            ],
            owner_notices=list(plan.owner_notices),
        )
        s.state_dir.mkdir(parents=True, exist_ok=True)
        self._run_id, self._persist = run_id, partial(self._write, manifest, run_id)
        # The manifest exists on disk, with path, size, age and reason, before anything is deleted.
        self._write(manifest, run_id)
        self._ledger.append(self._row("start", run_id, pid, manifest))
        try:
            # Checked again here: the planner's answer may be minutes old. The start row exists first, so a lookup
            # error (fail closed) still leaves a start and a failed end row in the ledger.
            manifest.protected_image_violations = protected_image_violations(s, p.docker)
            for entry in manifest.entries:
                self._run_entry(entry, root_only=plan.root_only)
        except ImageLookupError:
            # Fail closed: the image state is unknown, so the run ends as failed and the error reaches the caller.
            manifest.finished_at = p.clock.now()
            self._write(manifest, run_id)
            self._ledger.append(self._row("end", run_id, pid, manifest, failed=True))
            raise
        manifest.finished_at = p.clock.now()
        manifest.root_free_after = p.fs.free_bytes(s.root_mount.as_posix())
        self._write(manifest, run_id)
        failed = bool(manifest.protected_image_violations) or any(e.outcome is Outcome.FAILED for e in manifest.entries)
        self._ledger.append(self._row("end", run_id, pid, manifest, failed=failed))
        self._note_tree_gc(run_id, pid, manifest)
        self._pub.publish(
            CHECK_FILE,
            render_metrics(
                s,
                free_bytes=manifest.root_free_after,
                now=manifest.finished_at,
                images_ok=not manifest.protected_image_violations,
            ),
        )
        self._pub.publish(
            RUN_FILE,
            render_run_metrics(
                s,
                now=manifest.finished_at,
                freed_bytes=manifest.freed_bytes,
                success=not failed,
                planned_bytes=plan.total_bytes,
                owner_notice_bytes=sum(n.size_bytes for n in plan.owner_notices),
                owner_notice_paths=len(plan.owner_notices),
            ),
        )
        if what == "retention-apply" and not plan.root_only:
            # Only the full run cleans Docker; tmpfs and root-floor runs must not look like one.
            used = p.fs.used_percent(p.docker.data_root())
            self._pub.publish(APPLY_FILE, render_apply_metrics(s, now=manifest.finished_at, docker_used_percent=used))
        return manifest

    def _note_tree_gc(self, run_id: str, pid: int, manifest: Manifest) -> None:
        """One ledger note per run that removed tmpfs job trees: path, size, age and reason of each (the manifest has the rest)."""
        removed = [e for e in manifest.entries if e.candidate.category is Category.SHM and e.outcome is Outcome.DELETED]
        if not removed:
            return
        freed = sum(e.freed_bytes for e in removed)
        self._ledger.append(
            {
                "ts": iso(self._p.clock.now()),
                "event": "note",
                "id": f"{run_id}-tree-gc",
                "who": "retention",
                "class": "light",
                "what": f"tree gc: removed {len(removed)} idle tmpfs job tree(s), {freed // 2**20} MB",
                "where": self._s.shm_jobs_root.as_posix(),
                "host": self._s.host,
                "pid": pid,
                "kind": "tree-gc",
                "gc_freed_mb": freed // 2**20,
                "gc_removed": [
                    {
                        "tree": e.candidate.path,
                        "mb": e.freed_bytes // 2**20,
                        "age_min": int(e.candidate.age_seconds // 60),
                        "reason": e.candidate.reason,
                    }
                    for e in removed
                ],
                "manifest": str(self.manifest_path(run_id)),
                "review": "2026-11-26",
            }
        )

    def _write(self, manifest: Manifest, run_id: str) -> None:
        path = self.manifest_path(run_id)
        tmp = path.with_suffix(".tmp")
        # Readable by its owner only (it repeats ledger texts), and on the disk before anything is removed.
        tmp.unlink(missing_ok=True)
        with os.fdopen(os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w", encoding="utf-8") as out:
            out.write(manifest.model_dump_json(indent=2))
            out.flush()
            os.fsync(out.fileno())
        tmp.replace(path)

    def _run_entry(self, entry: ManifestEntry, *, root_only: bool = False) -> None:
        c = entry.candidate
        try:
            if root_only and not self._on_root_now(c):
                entry.outcome = Outcome.SKIPPED_UNSAFE
                entry.detail = "candidate no longer resolves to the root floor's filesystem"
                return
            if c.action == "docker_image_prune":
                if self._image_guard_failed(entry):
                    return
                self._remove_planned_image(entry, c)
            elif c.action == "docker_image_remove":
                if self._docker_silent(entry) or self._io_saturated(entry) or self._image_guard_failed(entry):
                    return
                self._remove_unused_image(entry, c)
                self._image_failures = 0
            elif c.action == "docker_container_remove":
                self._remove_stopped_task(entry, c)
            elif c.action == "prune_stale_files":
                if self._unsafe(entry, c, whole_path_resolves=True):
                    return
                cutoff = self._p.clock.now() - c.min_idle_seconds
                entry.freed_bytes = self._p.fs.prune_stale_files(c.path, cutoff, self._p.procs.open_paths)
                entry.outcome = Outcome.DELETED
            elif c.action == "prune_build_output":
                unsafe = partial(self._unsafe, entry, c, whole_path_resolves=True)
                if not unsafe():
                    prune_build_output(self._s, self._p, entry, unsafe)
            elif c.action == "docker_builder_prune":
                entry.freed_bytes = self._p.docker.prune_build_cache(round(c.age_seconds / 3600))
                entry.outcome = Outcome.DELETED
            else:
                self._remove_path(entry, c)
        except ImageLookupError as exc:
            entry.outcome = Outcome.FAILED
            entry.detail = f"ImageLookupError: {exc}"
            # One tagged image whose state is unknown stays and is reported; it does not stop the other entries.
            if c.action != "docker_image_remove":
                raise
            self._image_failures += 1
        except TreeChangedError as exc:
            # An entry vanished while the tree was re-read before removal: it is in use, so it stays.
            entry.outcome, entry.detail = Outcome.SKIPPED_RECENT, f"changed during the removal checks: {exc}"
        except PartialPruneError as exc:
            entry.outcome = Outcome.FAILED
            entry.freed_bytes = exc.freed_bytes
            entry.removed_path_bytes_hex = list(exc.removed_path_bytes_hex)
            entry.detail = f"{type(exc).__name__}: {exc}"
        except IncompleteTreeError as exc:
            entry.outcome, entry.detail = Outcome.FAILED, f"{type(exc).__name__}: {exc}"
            cause = exc.__cause__
            if (
                c.category is Category.SHM
                and c.action == "remove_path"
                and isinstance(cause, FileNotFoundError)
                and cause.filename == c.path
                and entry.freed_bytes == 0
                and not entry.removed_path_bytes_hex
            ):
                # device uses lstat: a replacement or dangling link is present, not absent.
                # docs/adr/node_disk_retention_adr.md, "Concurrent disappearance".
                try:
                    self._p.fs.device(c.path)
                except FileNotFoundError:
                    entry.outcome = Outcome.SKIPPED_MISSING
                    entry.detail = "candidate root disappeared concurrently; absence verified without attributing bytes"
                except OSError as probe_error:
                    entry.detail += f"; absence verification failed: {type(probe_error).__name__}: {probe_error}"
        except Exception as exc:
            entry.outcome = Outcome.FAILED
            entry.detail = f"{type(exc).__name__}: {exc}"

    def _on_root_now(self, candidate: Candidate) -> bool:
        p = self._p
        path = (
            p.docker.data_root()
            if candidate.action in DOCKER_ACTIONS
            else candidate.path
        )
        try:
            return p.fs.device(p.fs.resolve(path)) == p.fs.device(self._s.root_mount.as_posix())
        except FileNotFoundError:
            return False

    def _image_guard_failed(self, entry: ManifestEntry) -> bool:
        """Fail the image prune when a protected image drifted since the manifest was written."""
        found = protected_image_violations(self._s, self._p.docker)
        if not found:
            return False
        entry.outcome, entry.detail = Outcome.FAILED, "image prune refused: " + "; ".join(found)
        return True

    def _remove_planned_image(self, entry: ManifestEntry, candidate: Candidate) -> None:
        image_id = candidate.image_id
        if image_id is None or entry.image_removal_ref is None or candidate.path != f"docker:image:{image_id}":
            raise ImageLookupError("image candidate lacks the exact planned immutable ID")
        root = self._p.docker.data_root()
        before = self._p.fs.free_bytes(root)
        if not self._p.docker.remove_dangling_image(image_id, entry.image_removal_ref):
            entry.outcome = Outcome.SKIPPED_RECENT
            entry.detail = "planned image is no longer dangling or present"
            return
        entry.outcome = Outcome.DELETED
        # Docker rm reports deletion records, not the layer bytes reclaimed. Concurrent work on the same filesystem
        # can affect the measured free-space change, so never count this observation as attributed reclaimed bytes.
        entry.observed_filesystem_delta_bytes = self._p.fs.free_bytes(root) - before
        entry.detail = "exact image ID removal verified; attributable reclaimed bytes unavailable"

    def _docker_silent(self, entry: ManifestEntry) -> bool:
        """After two failures in a row the rest is not tried: a hung daemon would use up the run call by call."""
        if self._image_failures < _MAX_IMAGE_FAILURES:
            return False
        entry.outcome, entry.detail = Outcome.FAILED, "not tried: Docker failed on the images before it"
        return True

    def _io_saturated(self, entry: ManifestEntry) -> bool:
        """Keep the image while host I/O is saturated or unknown; every later one is asked again."""
        full, limit = self._p.pressure.full_avg10(), self._s.image_max_io_full_percent
        if full is not None and full <= limit:
            return False
        entry.outcome = Outcome.SKIPPED_IO_PRESSURE
        entry.detail = "I/O pressure cannot be read" if full is None else f"full I/O pressure {full:g} % over {limit:g} %"
        return True

    def _remove_unused_image(self, entry: ManifestEntry, candidate: Candidate) -> None:
        image_id, docker = candidate.image_id, self._p.docker
        if image_id is None or not candidate.image_refs:
            raise ImageLookupError("image candidate lacks the exact planned immutable ID or tags")
        # The plan may be minutes old: a service, job or container may have picked the image up since.
        services = self._p.services.service_images()
        record = ImageRecord(
            image_id=image_id,
            tags=tuple(candidate.image_refs),
            digests=tuple(candidate.image_digests),
            size_bytes=candidate.size_bytes,
            placed_at=None,
        )
        if services is None or services.uses(record):
            entry.outcome, entry.detail = Outcome.SKIPPED_RECENT, "service use changed or became unknown after planning"
            return
        if named_in(record, unfinished_job_texts(self._p.jobs.rows(), self._p.procs.is_alive)) is not None:
            entry.outcome, entry.detail = Outcome.SKIPPED_RECENT, "a job names the image since the plan was made"
            return
        use = image_use.load(self._s)
        gate = min(self._s.image_unused_days, self._s.image_unused_pressure_days) * 86400
        if use is None or self._p.clock.now() - use.seen.get(image_id, 0.0) < gate:
            entry.outcome, entry.detail = Outcome.SKIPPED_RECENT, "image use since the plan is recent or unknown"
            return
        root = docker.data_root()
        before = self._p.fs.free_bytes(root)
        if not docker.remove_unused_image(image_id, candidate.image_refs):
            entry.outcome = Outcome.SKIPPED_RECENT
            entry.detail = "image is gone, in use or tagged differently since the plan was made"
            return
        entry.outcome = Outcome.DELETED
        entry.observed_filesystem_delta_bytes = self._p.fs.free_bytes(root) - before
        entry.detail = "exact image removal verified; attributable reclaimed bytes unavailable"
        self._p.pressure.settle(self._s.image_pause_seconds)

    def _remove_stopped_task(self, entry: ManifestEntry, c: Candidate) -> None:
        tasks, now = self._p.tasks, self._p.clock.now()
        container_id = c.path.removeprefix("docker:container:")
        containers = tasks.containers()
        copy = next((t for t in containers if t.container_id == container_id), None)
        if copy is None:
            entry.outcome = Outcome.SKIPPED_MISSING
            return
        why = still_replaced(copy, containers, self._s, now)
        if why is not None:
            entry.outcome, entry.detail = Outcome.SKIPPED_RECENT, why
            return
        held = tasks.protected_file(container_id)
        if held is not None:
            entry.outcome, entry.detail = Outcome.SKIPPED_PROTECTED, held
            return
        if not tasks.remove(container_id):
            entry.outcome, entry.detail = Outcome.FAILED, "docker rm returned success but the container is still there"
            return
        entry.outcome, entry.freed_bytes = Outcome.DELETED, c.size_bytes
        entry.detail = f"stopped copy {copy.name} removed; its volumes were left alone"

    def _remove_path(self, entry: ManifestEntry, c: Candidate) -> None:
        self._touched = False
        try:
            self._check_and_remove(entry, c)
        finally:
            # A list describes something that went. Once the removal began it stays, whatever the result.
            if entry.record is not None and not self._touched:
                self._p.contents.discard(entry.record.contents)
                entry.record = None

    def _check_and_remove(self, entry: ManifestEntry, c: Candidate) -> None:
        p = self._p
        if not p.fs.exists(c.path):
            entry.outcome = Outcome.SKIPPED_MISSING
            return
        if self._unsafe(entry, c):
            return
        st = p.fs.stats(c.path)
        if self._protected(entry, st):
            return
        if c.activity_baseline_ts is not None:
            recent = st.newest_ts > c.activity_baseline_ts + 1.0
        else:
            recent = p.clock.now() - st.newest_ts < c.min_idle_seconds
        if recent:
            entry.outcome, entry.detail = Outcome.SKIPPED_RECENT, "used since the plan was made"
            return
        if c.category in (Category.SHM, Category.CI_JOB):
            if self._unpreserved(entry, c):
                return
            if c.category is Category.CI_JOB and self._unreproducible(entry, c):
                return
            # The checks take minutes on a large tree: a job that started on the path meanwhile keeps it.
            if self._unsafe(entry, c):
                return
            # The custody check takes time and reads the tree (atimes move); a write during it keeps the tree.
            after = p.fs.stats(c.path)
            if after.newest_mtime > st.newest_mtime:
                entry.outcome, entry.detail = Outcome.SKIPPED_RECENT, "written during the source custody check"
                return
            st = after
        if st.has_socket:
            entry.outcome, entry.detail = Outcome.SKIPPED_OPEN, "holds a Unix socket"
            return
        if in_use(c.path, p.procs.open_paths()):
            entry.outcome = Outcome.SKIPPED_OPEN
            return
        if in_use(c.path, p.docker.mount_sources()):
            entry.outcome = Outcome.SKIPPED_MOUNTED
            return
        saved: str | None = None
        # An old record needs no record of its own: each run would leave a new file with a longer name.
        is_record = is_within(c.path, self._s.shm_evidence_dir.as_posix())
        if c.category is not Category.PYTEST_SCRATCH and not is_record:
            try:
                contents = p.contents.record(c.path, self._run_id)
                owners, jobs = owners_and_jobs(c.path, p.jobs.rows(), p.fs)
                entry.record = TreeRecord(contents=contents, owners=owners, jobs=jobs)
                saved = p.evidence.save(c.path) if c.save_evidence else None
                self._persist()  # the record is on disk before anything goes
            except EvidenceNotSavedError as exc:
                entry.outcome, entry.detail = Outcome.SKIPPED_UNSAFE, f"evidence not saved: {exc}"
                return
            # Copying takes time: a job, a mount or a process may have taken the tree meanwhile.
            if self._unsafe(entry, c):
                return
            used = in_use(c.path, p.procs.open_paths()) or in_use(c.path, p.docker.mount_sources())
            last = p.fs.stats(c.path)
            if self._protected(entry, last):
                return
            if used or last.newest_mtime > st.newest_mtime:
                entry.outcome, entry.detail = Outcome.SKIPPED_RECENT, "used while its evidence was saved"
                return
            if c.save_evidence:
                entry.detail = f"evidence saved to {saved}" if saved else "holds no evidence file"
        self._touched = True
        try:
            p.fs.remove(c.path)
        except PermissionError:
            # Job containers leave root-owned files behind; a one-shot helper container removes them.
            p.docker.remove_path_as_root(c.path)
            entry.detail = "; ".join(filter(None, [entry.detail, "removed through the root helper container"]))
        if p.fs.exists(c.path):
            entry.outcome, entry.detail = Outcome.FAILED, "path still exists after removal"
            return
        entry.outcome, entry.freed_bytes = Outcome.DELETED, st.size_bytes

    def _protected(self, entry: ManifestEntry, stats: TreeStats) -> bool:
        """Protected data may have arrived since the plan, with an old write time, so it is looked for again."""
        if stats.protected is None:
            return False
        entry.outcome, entry.detail = Outcome.SKIPPED_PROTECTED, f"protected data: {stats.protected}"
        return True

    def _unreproducible(self, entry: ManifestEntry, c: Candidate) -> bool:
        """Re-check just before removal that a ci-job dir still holds its own Git work or lock file; unknown keeps it."""
        try:
            found = self._p.provenance.inspect(c.path)
        except SourceCustodyUnknownError as exc:
            entry.outcome, entry.detail = Outcome.SKIPPED_UNPRESERVED_SOURCE, f"source custody unknown: {exc}"
            return True
        if found.reproducible:
            return False
        entry.outcome = Outcome.SKIPPED_UNREPRODUCIBLE_SOURCE
        entry.detail = "no Git work tree or lock file of its own at this path"
        return True

    def _unpreserved(self, entry: ManifestEntry, c: Candidate) -> bool:
        """Re-check source custody just before removing a tmpfs tree; unknown custody keeps it."""
        if c.released_ts is not None:
            p = self._p
            kept = why_kept(c.path, p.fs.stats(c.path), c.released_ts, c.released_commit, p.jobs.rows(), p.fs, p.procs)
            if kept is None:
                return False
            entry.outcome, entry.detail = Outcome.SKIPPED_RECENT, f"released, but {kept}"
            return True
        try:
            reason = self._p.custody.unpreserved_work(c.path)
        except SourceCustodyUnknownError as exc:
            reason = f"source custody unknown: {exc}"
        if reason is None:
            return False
        entry.outcome, entry.detail = Outcome.SKIPPED_UNPRESERVED_SOURCE, reason
        return True

    def _unsafe(self, entry: ManifestEntry, c: Candidate, *, whole_path_resolves: bool = False) -> bool:
        """Re-check path safety just before deleting, re-reading the job ledger (an unreadable one raises)."""
        p = self._p
        if c.category is Category.SHM:
            marker = read_cache_marker(p.fs, c.path)
            if marker != c.cache_marker:
                entry.outcome, entry.detail = Outcome.SKIPPED_UNSAFE, "cache ownership or release changed after planning"
                return True
            if marker is not None:
                _, active = job_lanes(p.jobs.rows(), p.procs.is_alive)
                if marker.owner in active:
                    entry.outcome, entry.detail = Outcome.SKIPPED_UNSAFE, "cache owner started a job after planning"
                    return True
        jobs = running_jobs(self._s, p.jobs, p.procs)
        found = unsafe_reason(self._s, p.fs, c.path, jobs, p.fs.mount_points(), whole_path_resolves=whole_path_resolves)
        if found is None:
            return False
        entry.outcome, entry.detail = found
        return True

    def _row(self, event: str, run_id: str, pid: int, manifest: Manifest, failed: bool = False) -> dict[str, object]:
        row: dict[str, object] = {
            "ts": iso(self._p.clock.now()),
            "event": event,
            "id": run_id,
            "who": "retention",
            "class": "io-light",
            "what": self._what,
            "host": self._s.host,
            "pid": pid,
        }
        if event == "end":
            row |= {
                "result": "exit=1" if failed else "exit=0",
                "freed_bytes": manifest.freed_bytes,
                "root_free_before": manifest.root_free_before,
                "root_free_after": manifest.root_free_after,
                "manifest": str(self.manifest_path(run_id)),
                "owner_notice_paths": len(manifest.owner_notices),
                "owner_notice_bytes": sum(n.size_bytes for n in manifest.owner_notices),
            }
        return row
