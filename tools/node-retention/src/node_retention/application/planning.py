"""Build the prune plan from the policy thresholds. Read-only: nothing is deleted here."""

from __future__ import annotations

from pathlib import PurePosixPath

from node_retention.application.build_outputs import BuildOutputPolicy
from node_retention.application.floor_step_down import FloorStepDown
from node_retention.application.image_retention import UnusedImagePolicy, under_pressure
from node_retention.application.planning_types import (
    Ports,
    UnknownPullRequests,
    UnobservedCustody,
    UnobservedProvenance,
)
from node_retention.application.pytest_scratch import PytestScratchPolicy
from node_retention.application.safety import protected_image_violations, running_jobs, unsafe_reason
from node_retention.application.shm_trees import ShmTreePolicy
from node_retention.application.stopped_tasks import stopped_task_candidates
from node_retention.application.unobserved import unobserved_skip
from node_retention.config import Settings
from node_retention.domain.errors import FilesystemTypeUnknownError, IncompleteTreeError, TaskLookupError
from node_retention.domain.models import (
    DOCKER_ACTIONS,
    Candidate,
    Category,
    DanglingImage,
    OwnerNotice,
    Plan,
    Skipped,
    TreeStats,
)
from node_retention.domain.protection import ProtectedItem
from node_retention.domain.rules import in_use, is_within, matches_any, name_matches_any

__all__ = ["Planner", "Ports", "UnknownPullRequests", "UnobservedCustody", "UnobservedProvenance"]

HOUR = 3600.0
DAY = 86400.0


class Planner:
    def __init__(self, settings: Settings, ports: Ports) -> None:
        self._s = settings
        self._p = ports
        self._open: set[str] = set()
        self._mounts: set[str] = set()
        self._mount_points: set[str] = set()
        self._jobs: set[str] = set()
        self._image_violations: list[str] = []
        self._now = 0.0
        self._root_dev_id: int | None = None
        self._docker_root_on_root: bool | None = None
        self._root_only = False
        self.candidates: list[Candidate] = []
        self.skipped: list[Skipped] = []
        self.owner_notices: list[OwnerNotice] = []

    def build_shm(self) -> Plan:
        """Plan only the tmpfs job trees (the `shm-gc` command: gate end hook and the 10-minute guard)."""
        self._root_only = False
        self._prepare()
        unknown = self._shm()
        if unknown:
            # Nothing is collected and the run fails, so its metric and alert show it.
            raise FilesystemTypeUnknownError(f"filesystem type unknown, nothing collected: {', '.join(unknown)}")
        self._pytest_scratch()
        return self._plan(free=self._p.fs.free_bytes(self._s.root_mount.as_posix()), budget_used=0)

    def _prepare(self) -> None:
        p = self._p
        self._now = p.clock.now()
        self._open = p.procs.open_paths()
        self._mounts = p.docker.mount_sources()
        self._mount_points = p.fs.mount_points()
        # Fails closed: an unreadable ledger raises here, before any candidate exists.
        self._jobs = running_jobs(self._s, p.jobs, p.procs)
        self.candidates, self.skipped, self.owner_notices = [], [], []

    def build(self, *, root_only: bool = False, docker_data: bool = True) -> Plan:
        """The full plan; without `docker_data` it covers files only, which is enough to list what the owner's list keeps."""
        s, p = self._s, self._p
        self._root_only = root_only
        self._prepare()
        self._evidence()
        self._tarballs()
        self._tmp()
        if not root_only:
            self._shm()
            self._pytest_scratch()
        self._ci_scratch()
        self._build_outputs()
        free = p.fs.free_bytes(s.root_mount.as_posix())
        # Only bytes on the floor's own filesystem count toward it: tmpfs, a separate `/tmp` volume and Docker's
        # data root free nothing on `/` (docs/adr/node_disk_retention_adr.md, "Root floor on its own device").
        budget_used = self._tool_caches(free, self._root_bytes())
        if docker_data:
            self._docker(root_only=root_only)
        step_days: float | None = None
        if free + self._root_bytes() < s.floor_bytes:
            step = FloorStepDown(s, p, self._gate, self._now, self.skipped, self.owner_notices)
            chosen, step_days = step.candidates(s.floor_bytes - free - self._root_bytes(), self._is_candidate)
            self.candidates.extend(chosen)
            # A job dir the step-down takes whole covers the build output inside it: count those bytes once.
            whole = [c.path for c in chosen]
            self.candidates = [
                c
                for c in self.candidates
                if c.category is not Category.BUILD_OUTPUT or not any(is_within(c.path, w) for w in whole)
            ]
        if root_only:
            self.candidates = [candidate for candidate in self.candidates if self._on_root(candidate)]
        return self._plan(free=free, budget_used=budget_used, step_days=step_days)

    def _plan(self, free: int, budget_used: int, step_days: float | None = None) -> Plan:
        s = self._s
        reclaimable = self._root_bytes()
        unmet = ""
        if free + reclaimable < s.floor_bytes:
            base_days = min(s.ci_scratch_days, s.evidence_days)
            hint = (
                f"; the step-down is disabled (no floor_step_days entry is below the {base_days:g}-day base gates)"
                if not [d for d in s.floor_step_days if d < base_days] and (s.ci_job_roots or s.ci_scratch_roots)
                else ""
            )
            unmet = (
                f"candidates free {reclaimable / 1024**3:.2f} GiB on {s.root_mount.as_posix()}, "
                f"{(s.floor_bytes - free - reclaimable) / 1024**3:.2f} GiB short of the floor after every rule "
                "and the step-down; what is left is kept (see skipped)" + hint
            )
        # A path judged by several rules keeps its last reason; a candidate is not also listed as skipped.
        chosen = {c.path for c in self.candidates}
        skipped = list({sk.path: sk for sk in self.skipped if sk.path not in chosen}.values())
        return Plan(
            host=s.host,
            generated_at=self._now,
            root_free_bytes=free,
            root_floor_bytes=s.floor_bytes,
            budget_bytes=s.budget_bytes,
            budget_used_bytes=budget_used,
            root_only=self._root_only,
            floor_violated=free < s.floor_bytes,
            root_reclaimable_bytes=reclaimable,
            floor_step_days=step_days,
            floor_unmet_reason=unmet,
            candidates=self.candidates,
            skipped=skipped,
            owner_notices=list(self.owner_notices),
            protected_image_violations=self._image_violations,
        )

    # -- floor accounting ------------------------------------------------------------

    def _is_candidate(self, path: str) -> bool:
        # A build-output entry removes only part of its project, so the step-down may still take that dir whole.
        return any(c.path == path and c.category is not Category.BUILD_OUTPUT for c in self.candidates)

    def _on_root(self, cand: Candidate) -> bool:
        """True when deleting `cand` frees space on the floor's filesystem (same `st_dev` as `root_mount`)."""
        if cand.action in DOCKER_ACTIONS:
            return self._docker_on_root()
        return self._path_on_root(cand.path)

    def _path_on_root(self, path: str) -> bool:
        try:
            return self._p.fs.device(path) == self._root_dev()
        except FileNotFoundError:
            return False

    def _root_dev(self) -> int:
        if self._root_dev_id is None:
            self._root_dev_id = self._p.fs.device(self._s.root_mount.as_posix())
        return self._root_dev_id

    def _docker_on_root(self) -> bool:
        if self._docker_root_on_root is None:
            # Follow a symlinked data root: lstat of the link reports the device the link sits on, not the data.
            self._docker_root_on_root = self._path_on_root(self._p.fs.resolve(self._p.docker.data_root()))
        return self._docker_root_on_root

    def _root_bytes(self) -> int:
        # Tagged images share layers and may be skipped on I/O pressure: their sizes promise nothing to the floor.
        firm = (c for c in self.candidates if c.action != "docker_image_remove")
        return sum(c.size_bytes for c in firm if self._on_root(c))

    # -- selection helpers -------------------------------------------------------------

    def _gate(
        self, path: str, category: Category, min_age_s: float, reason: str, idle_s: float | None = None,
        read_limit_s: float | None = None,
    ) -> Candidate | None:
        """Return a candidate when `path` is old enough, idle, unprotected and not in use.

        `min_age_s` applies to the newest write; `idle_s` (default: the policy's idle window) to the newest
        read or write. Past `read_limit_s` without a write, reads no longer count. The reason a path is kept is recorded in `skipped`.
        """
        p, s = self._p, self._s
        if not p.fs.exists(path):
            return None
        if self._root_only and not self._path_on_root(path):
            return None
        idle_gate = s.idle_hours * HOUR if idle_s is None else idle_s
        try:
            st = p.fs.stats(path)
        except IncompleteTreeError as exc:
            # One tree that cannot be read completely is kept; the rest of the plan goes on.
            self.skipped.append(unobserved_skip(path, exc))
            return None
        age = max(0.0, self._now - st.newest_mtime)
        idle = max(0.0, self._now - st.newest_ts)
        if st.protected is not None:
            old = age >= min_age_s and idle >= idle_gate
            self.skipped.append(self._kept(path, st, st.protected, old=old))
            return None
        if matches_any(path, s.protected_globs):
            self.skipped.append(Skipped(path=path, size_bytes=st.size_bytes, reason="protected path"))
            return None
        unsafe = unsafe_reason(s, p.fs, path, self._jobs, self._mount_points)
        if unsafe is not None:
            self.skipped.append(Skipped(path=path, size_bytes=st.size_bytes, reason=unsafe[1]))
            return None
        if st.has_socket:
            self.skipped.append(Skipped(path=path, size_bytes=st.size_bytes, reason="holds a Unix socket"))
            return None
        if age < min_age_s:
            reason_text = f"written {age / HOUR:.1f} h ago, gate {min_age_s / HOUR:.0f} h"
            self.skipped.append(Skipped(path=path, size_bytes=st.size_bytes, reason=reason_text))
            return None
        if read_limit_s is not None and age >= max(read_limit_s, idle_gate):
            idle = age  # only reads are recent, and a scan of the node makes those
        if idle < idle_gate:
            reason_text = f"used {idle / HOUR:.1f} h ago, gate {idle_gate / HOUR:.0f} h"
            self.skipped.append(Skipped(path=path, size_bytes=st.size_bytes, reason=reason_text))
            return None
        if in_use(path, self._open):
            self.skipped.append(Skipped(path=path, size_bytes=st.size_bytes, reason="open by a process"))
            return None
        if in_use(path, self._mounts):
            self.skipped.append(Skipped(path=path, size_bytes=st.size_bytes, reason="mounted into a container"))
            return None
        return Candidate(
            category=category,
            action="remove_path",
            path=path,
            size_bytes=st.size_bytes,
            age_seconds=age,
            min_idle_seconds=idle_gate,
            reason=reason,
        )

    def _add(self, cand: Candidate | None) -> None:
        if cand is not None:
            self.candidates.append(cand)

    # -- rules ---------------------------------------------------------------------------

    def _children(self, root: str) -> list[str]:
        if self._root_only and not self._path_on_root(root):
            return []
        return self._p.fs.children(root)

    def _evidence(self) -> None:
        s = self._s
        gate = s.evidence_days * DAY
        reason = f"CI evidence untouched for {s.evidence_days:g} days"
        for path in self._children(s.ci_root.as_posix()):
            if name_matches_any(PurePosixPath(path).name, s.evidence_globs):
                self._add(self._gate(path, Category.EVIDENCE, gate, reason))
        for path in self._children(s.shm_evidence_dir.as_posix()):
            self._add(self._gate(path, Category.EVIDENCE, gate, reason))
        for path in self._children((s.ci_root / "jra").as_posix()):
            if "evidence" in PurePosixPath(path).name:
                self._add(self._gate(path, Category.EVIDENCE, gate, reason))

    def _tarballs(self) -> None:
        s = self._s
        reason = f"CI git-archive tarball older than {s.tarball_days:g} days"
        for path in self._children(s.home.as_posix()):
            if name_matches_any(PurePosixPath(path).name, s.tarball_globs):
                self._add(self._gate(path, Category.TARBALL, s.tarball_days * DAY, reason))

    def _ci_scratch(self) -> None:
        s = self._s
        reason = f"CI scratch untouched for {s.ci_scratch_days:g} days"
        for root in s.ci_scratch_roots:
            for path in self._children(root.as_posix()):
                self._add(self._gate(path, Category.CI_SCRATCH, s.ci_scratch_days * DAY, reason))

    def _build_outputs(self) -> None:
        """Build output of idle non-git projects; the rules live in `build_outputs.py`."""
        policy = BuildOutputPolicy(
            self._s, self._p, self.skipped, self._now, self._jobs, self._mount_points, self._open | self._mounts
        )
        self.candidates.extend(
            policy.candidates(
                [c.path for c in self.candidates], on_filesystem=self._path_on_root if self._root_only else None
            )
        )

    def _tmp(self) -> None:
        s = self._s
        reason = f"job leftover idle for {s.tmp_idle_days:g} days"
        for path in self._children(s.tmp_root.as_posix()):
            if self._p.fs.owned_by_current_user(path):
                self._add(self._gate(path, Category.TMP, s.tmp_idle_days * DAY, reason))

    def _shm(self) -> list[str]:
        """Job trees; the rules live in `shm_trees.py` (docs/adr/node_disk_retention_adr.md). Returns the roots whose
        filesystem type could not be read."""
        policy = ShmTreePolicy(self._s, self._p, self._gate, self.skipped, self._now, self._open | self._mounts)
        for cand in policy.candidates():
            self._add(cand)
        return policy.unknown_roots

    def _pytest_scratch(self) -> None:
        """Dead pytest runs on the scratch volumes; the rules live in `pytest_scratch.py`."""
        policy = PytestScratchPolicy(self._s, self._p, self._gate, self.skipped)
        for cand in policy.candidates():
            self._add(cand)

    def _tool_caches(self, free: int, freed_on_root: int) -> int:
        """Prune the least recently used tool caches only when the budget or the floor needs it."""
        s, p = self._s, self._p
        stale_units = [u.as_posix() for u in s.stale_file_units]
        units = [u.as_posix() for u in s.cache_units]
        for root in s.cache_roots:
            units.extend(self._children(root.as_posix()))
        units = [u for u in dict.fromkeys(units) if u not in stale_units]
        if self._root_only:
            units = [u for u in units if self._path_on_root(u)]
            stale_units = [u for u in stale_units if self._path_on_root(u)]
        sized = self._sized(units)
        stale_sized = self._sized(stale_units, whole=False)
        # A unit inside another unit (uv `environments-v2/<hash>` under its cache) is already in the outer size.
        everything = [u for u, _ in sized + stale_sized]
        used = sum(
            st.size_bytes for u, st in sized + stale_sized if not any(o != u and is_within(u, o) for o in everything)
        )
        # Two needs: the budget counts every cache wherever it lives; the floor counts only bytes on `/`.
        need_budget = 0 if self._root_only else max(used - s.budget_bytes, 0)
        need_floor = max(s.floor_bytes - (free + freed_on_root), 0)
        if need_budget == 0 and need_floor == 0:
            return used
        gained_budget = gained_floor = 0

        def met() -> bool:
            return gained_budget >= need_budget and gained_floor >= need_floor

        def useless(path: str) -> bool:
            # Once the budget is met, a cache on another filesystem cannot help the floor.
            return gained_budget >= need_budget and not self._path_on_root(path)

        cutoff = self._now - s.idle_hours * HOUR
        for path, _ in sorted(stale_sized, key=lambda item: item[1].newest_ts):
            if met():
                break
            if useless(path):
                continue
            if matches_any(path, s.protected_globs) or in_use(path, self._mounts):
                continue
            unsafe = unsafe_reason(s, p.fs, path, self._jobs, self._mount_points, whole_path_resolves=True)
            if unsafe is not None:
                self.skipped.append(Skipped(path=path, size_bytes=0, reason=unsafe[1]))
                continue
            found = p.fs.stale_files(path, cutoff)
            if found.size_bytes > 0:
                self.candidates.append(
                    Candidate(
                        category=Category.STALE_CACHE_FILES,
                        action="prune_stale_files",
                        path=path,
                        size_bytes=found.size_bytes,
                        age_seconds=0,
                        min_idle_seconds=s.idle_hours * HOUR,
                        reason=f"{found.count} cache files not read or written for {s.idle_hours:g} h",
                    )
                )
                gained_budget += found.size_bytes
                gained_floor += found.size_bytes if self._path_on_root(path) else 0
        chosen: list[str] = []
        for path, st in sorted(sized, key=lambda item: item[1].newest_ts):
            if met():
                break
            if useless(path):
                continue
            if any(is_within(path, c) or is_within(c, path) for c in chosen):
                # Nested in (or holding) a unit already chosen: its bytes are counted once, and a uv cache keeps
                # its archive while its idle environments go (docs/adr/node_disk_retention_adr.md).
                reason = "nested with a cache unit already chosen"
                self.skipped.append(Skipped(path=path, size_bytes=st.size_bytes, reason=reason))
                continue
            cand = self._gate(
                path, Category.TOOL_CACHE, s.idle_hours * HOUR, "least recently used tool cache over budget or floor"
            )
            if cand is not None:
                self.candidates.append(cand)
                chosen.append(path)
                gained_budget += cand.size_bytes
                gained_floor += cand.size_bytes if self._path_on_root(path) else 0
        return used

    def _kept(self, path: str, stats: TreeStats, item: ProtectedItem, *, old: bool) -> Skipped:
        return Skipped(
            path=path, size_bytes=stats.size_bytes, reason=f"protected data: {item}", protected=item,
            last_used_ts=stats.newest_ts if old else None,
        )

    def _sized(self, units: list[str], *, whole: bool = True) -> list[tuple[str, TreeStats]]:
        """Caches with their size. One that cannot be read neither counts nor goes. Nor does one with protected data when it
        could only go `whole`; where single files go, the others still do."""
        found: list[tuple[str, TreeStats]] = []
        for unit in units:
            if not self._p.fs.exists(unit):
                continue
            try:
                stats = self._p.fs.stats(unit)
            except IncompleteTreeError as exc:
                self.skipped.append(unobserved_skip(unit, exc))
                continue
            if stats.protected is None or not whole:
                found.append((unit, stats))
            else:
                old = self._now - stats.newest_ts >= self._s.idle_hours * HOUR
                self.skipped.append(self._kept(unit, stats, stats.protected, old=old))
        return found

    def _untagged_age(self, image: DanglingImage) -> float:
        return 0.0 if image.placed_at is None else max(0.0, self._now - image.placed_at)

    def _docker(self, *, root_only: bool = False) -> None:
        d = self._p.docker
        # A drifted or missing protected image blocks every image prune and is reported as a failure.
        self._image_violations = protected_image_violations(self._s, d)
        if root_only and not self._docker_on_root():
            self.skipped.append(
                Skipped(
                    path="docker:data-root",
                    size_bytes=0,
                    reason="Docker data is on a different filesystem from the root floor",
                )
            )
            return
        pressure = under_pressure(self._s, self._p)
        dangling = d.dangling_images()
        if self._image_violations:
            for line in self._image_violations:
                self.skipped.append(
                    Skipped(
                        path="docker:dangling-images", size_bytes=sum(row.size_bytes for row in dangling), reason=line
                    )
                )
        else:
            old = [row for row in dangling if self._untagged_age(row) >= self._s.image_untagged_hours * 3600]
            self.skipped.extend(
                Skipped(
                    path=f"docker:image:{row.image_id}",
                    size_bytes=row.size_bytes,
                    reason=f"untagged image stored less than {self._s.image_untagged_hours:g} h ago, or at an unknown time",
                )
                for row in dangling
                if row not in old
            )
            self.candidates.extend(
                Candidate(
                    category=Category.DOCKER_IMAGES,
                    action="docker_image_prune",
                    path=f"docker:image:{row.image_id}",
                    image_id=row.image_id,
                    size_bytes=row.size_bytes,
                    age_seconds=self._untagged_age(row),
                    reason="dangling images, not referenced by any container (size is an upper bound; layers may be shared)",
                )
                for row in old
            )
            policy = UnusedImagePolicy(self._s, self._p, self.skipped, self._now, pressure=pressure)
            self.candidates.extend(policy.candidates())
        try:
            stopped, kept = stopped_task_candidates(self._s, self._p, self._now)
        except TaskLookupError as exc:
            stopped, kept = [], [Skipped(path="docker:stopped-tasks", size_bytes=0, reason=str(exc))]
        self.candidates.extend(stopped)
        self.skipped.extend(kept)
        days = self._s.docker_build_cache_pressure_days if pressure else self._s.docker_build_cache_days
        cache = d.build_cache_reclaimable()
        if cache > 0:
            self.candidates.append(
                Candidate(
                    category=Category.DOCKER_BUILD_CACHE,
                    action="docker_builder_prune",
                    path="docker:build-cache",
                    size_bytes=cache,
                    age_seconds=days * DAY,
                    reason=f"build cache unused for {days} days (size is an upper bound)",
                )
            )
