"""In-memory implementations of the ports, used instead of mocks."""

from __future__ import annotations

from collections.abc import Callable
from fnmatch import fnmatch
from pathlib import Path

from node_retention.config import GIB, Settings
from node_retention.domain.errors import EvidenceNotSavedError, LedgerUnreadableError
from node_retention.domain.images import ImageRecord, ServiceImages
from node_retention.domain.models import DanglingImage, StaleFiles, TreeProvenance, TreeStats
from node_retention.domain.protection import ProtectedItem
from node_retention.domain.rules import OpenPrs
from node_retention.domain.tasks import TaskContainer
from node_retention.domain.tree_record import TreeContents
from node_retention.protected_data_file import read_protected_data

NOW = 2_000_000_000.0
DAY = 86400.0
HOUR = 3600.0
ROOT_DEV = 1
SHM_DEV = 2
DOCKER_DEV = 3


class FakeFs:
    """Paths map to (size, newest_ts, owned_by_me). A directory's children are paths one level below it."""

    def __init__(self, root_free: int) -> None:
        self.nodes: dict[str, tuple[int, float, float, bool]] = {}
        self.root_free = root_free
        self.changed: dict[str, float] = {}  # change time of a path, when later than its write
        self.used = 50.0
        self.volume_used: dict[str, int] = {}
        self.strict_atime = True
        self.foreign: set[str] = set()  # trees that hold files of a third user
        self.removed: list[str] = []
        self.stale: dict[str, int] = {}
        self.pruned_stale: list[str] = []
        self.refuse_removal: set[str] = set()
        self.symlinks: dict[str, str] = {}  # path prefix -> where it really points
        self.mounts: set[str] = set()
        self.sockets: set[str] = set()  # trees that contain a Unix socket
        self.on_stats = lambda path: None  # hook: runs before each stats() call
        # path prefix -> device id; the longest prefix wins, default ROOT_DEV (tmpfs and Docker's data root apart)
        self.devices: dict[str, int] = {"/dev/shm": SHM_DEV, "/var/lib/docker": DOCKER_DEV}
        self.protected: dict[str, ProtectedItem | None] = {}  # tree -> the protected data it holds
        self.filesystems: dict[str, str | None] = {"/dev/shm": "tmpfs"}
        self.records: dict[str, str] = {}  # path of a record file -> its text

    def times(self, path: str) -> tuple[int, int]:
        node = self.nodes[path]
        return int(node[2] * 1e9), int(node[1] * 1e9)

    def set_times(self, path: str, times: tuple[int, int]) -> None:
        size, _, _, owned = self.nodes[path]
        self.nodes[path] = (size, times[1] / 1e9, times[0] / 1e9, owned)

    def device(self, path: str) -> int:
        best, dev = "", ROOT_DEV
        for prefix, value in self.devices.items():
            if (path == prefix or path.startswith(prefix.rstrip("/") + "/")) and len(prefix) > len(best):
                best, dev = prefix, value
        return dev

    def filesystem_type(self, path: str) -> str | None:
        best, kind = "", "ext4"
        for prefix, value in self.filesystems.items():
            if (path == prefix or path.startswith(prefix.rstrip("/") + "/")) and len(prefix) > len(best):
                best, kind = prefix, value
        return kind

    def read_record(self, path: str) -> str | None:
        return self.records.get(path)

    def read_cache_record(self, path: str) -> str | None:
        return self.records.get(path)

    def add(self, path: str, size: int, age_s: float, owned: bool = True, read_age_s: float | None = None) -> None:
        """`age_s` is the age of the newest write; `read_age_s` the age of the newest read (default: same)."""
        self.nodes[path] = (size, NOW - age_s, NOW - (age_s if read_age_s is None else read_age_s), owned)

    def children(self, path: str) -> list[str]:
        prefix = path.rstrip("/") + "/"
        return sorted(p for p in self.nodes if p.startswith(prefix) and "/" not in p[len(prefix) :])

    def find_dirs(self, path: str, names: list[str], max_depth: int) -> list[str]:
        prefix = path.rstrip("/") + "/"
        found: list[str] = []
        for node in sorted(self.nodes):
            if not node.startswith(prefix):
                continue
            parts = node[len(prefix) :].split("/")
            if len(parts) > max_depth or ".git" in parts or node in self.records:
                continue
            if not any(fnmatch(parts[-1], glob) for glob in names):
                continue
            # outermost only: an ancestor below `path` that matches already covers this one
            if any(fnmatch(part, glob) for part in parts[:-1] for glob in names):
                continue
            found.append(node)
        return found

    def stats(self, path: str) -> TreeStats:
        self.on_stats(path)
        size, mtime, atime, _ = self.nodes[path]
        return TreeStats(
            size_bytes=size, newest_mtime=mtime, newest_atime=atime, newest_ctime=max(mtime, self.changed.get(path, 0.0)),
            has_socket=path in self.sockets, protected=self.protected.get(path),
        )

    def resolve(self, path: str) -> str:
        for link, target in self.symlinks.items():
            if path == link or path.startswith(link + "/"):
                return target + path[len(link) :]
        return path

    def mount_points(self) -> set[str]:
        return set(self.mounts)

    def exists(self, path: str) -> bool:
        return path in self.nodes

    def stale_files(self, path: str, cutoff_ts: float) -> StaleFiles:
        size = self.stale.get(path, 0)
        return StaleFiles(size_bytes=size, count=1 if size else 0)

    def prune_stale_files(self, path: str, cutoff_ts: float, open_paths: Callable[[], set[str]]) -> int:
        size = self.stale.pop(path, 0)
        self.root_free += size
        self.pruned_stale.append(path)
        return size

    def is_dir(self, path: str) -> bool:
        return path not in self.records

    def owned_by_user_or_root(self, path: str) -> bool:
        below = [node[3] for p, node in self.nodes.items() if p == path or p.startswith(path + "/")]
        return all(below) and path not in self.foreign

    def owned_by_current_user(self, path: str) -> bool:
        return self.nodes[path][3]

    def records_every_read(self, path: str) -> bool:
        return self.strict_atime

    def free_bytes(self, path: str) -> int:
        return self.root_free

    def used_bytes(self, path: str) -> int:
        return self.volume_used[path]

    def used_percent(self, path: str) -> float:
        return self.used

    def remove(self, path: str) -> None:
        if path in self.refuse_removal:
            raise PermissionError(path)
        size = self.nodes.pop(path)[0]
        self.root_free += size
        self.removed.append(path)


class FakeProcs:
    def __init__(self, open_paths: set[str] | None = None, alive: set[int] | None = None) -> None:
        self.open = open_paths or set()
        self.alive = alive or set()

    def open_paths(self) -> set[str]:
        return set(self.open)

    def is_alive(self, pid: int) -> bool:
        return pid in self.alive


class FakeDocker:
    def __init__(self, mounts: set[str] | None = None, dangling: int = 0, cache: int = 0) -> None:
        self.mounts = mounts or set()
        self.dangling = dangling
        self.dangling_inventory = {"sha256:" + "c" * 64: dangling} if dangling else {}
        self.dangling_placed: dict[str, float | None] = {}
        self.cache = cache
        self.calls: list[str] = []
        self.images: dict[str, str] = {}  # reference -> image id
        self.on_root_remove = lambda path: None
        self.root_dir = "/var/lib/docker"
        self.tagged: dict[str, ImageRecord] = {}
        self.in_use: set[str] = set()
        self.registry: set[str] = set()
        self.registry_asked: list[str] = []
        self.on_remove_image = lambda image_id: None  # hook: runs before each tagged image removal

    def tagged_images(self) -> list[ImageRecord]:
        return list(self.tagged.values())

    def container_image_ids(self) -> set[str]:
        return set(self.in_use)

    def registry_has(self, digest_ref: str) -> bool:
        self.registry_asked.append(digest_ref)
        return digest_ref in self.registry

    def remove_unused_image(self, image_id: str, refs: list[str]) -> bool:
        self.on_remove_image(image_id)
        image = self.tagged.get(image_id)
        if image is None or image_id in self.in_use or set(image.tags) != set(refs):
            return False
        del self.tagged[image_id]
        self.calls.append(f"image-remove:{image.tags[0]}")
        return True

    def data_root(self) -> str:
        return self.root_dir

    def mount_sources(self) -> set[str]:
        return set(self.mounts)

    def dangling_images(self) -> list[DanglingImage]:
        return [
            DanglingImage(image_id=image_id, size_bytes=size, placed_at=self.dangling_placed.get(image_id, NOW - 7 * DAY))
            for image_id, size in self.dangling_inventory.items()
        ]

    def build_cache_reclaimable(self) -> int:
        return self.cache

    def remove_path_as_root(self, path: str) -> None:
        self.calls.append(f"root-rm:{path}")
        self.on_root_remove(path)

    def image_id(self, ref: str) -> str | None:
        return self.images.get(ref)

    def remove_dangling_image(self, image_id: str, temporary_ref: str) -> bool:
        if image_id not in self.dangling_inventory or image_id in self.images.values():
            return False
        self.calls.append("image")
        del self.dangling_inventory[image_id]
        return True

    def prune_build_cache(self, older_than_hours: int) -> int:
        self.calls.append(f"builder:{older_than_hours}")
        return self.cache


class FakeLedger:
    """Records appended rows; `job_rows` is what the job-ledger reader returns."""

    def __init__(self, job_rows: list[dict[str, object]] | None = None) -> None:
        self.rows: list[dict[str, object]] = []
        self.job_rows: list[dict[str, object]] = job_rows or []
        self.unreadable = False

    def append(self, row: dict[str, object]) -> None:
        self.rows.append(row)

    def read_rows(self) -> list[dict[str, object]]:
        if self.unreadable:
            raise LedgerUnreadableError("ledger unreadable (test)")
        return list(self.job_rows)


class FakeJobs:
    """JobLedger port backed by a FakeLedger."""

    def __init__(self, ledger: FakeLedger) -> None:
        self.ledger = ledger
        self.skipped_lines: list[int] = []

    def rows(self) -> list[dict[str, object]]:
        return self.ledger.read_rows()


class FakePrs:
    """Numbers alone, or `(repo, number)` pairs with the repositories the feed covers."""

    def __init__(
        self, numbers: set[int] | None = None, by_repo: set[tuple[str, int]] | None = None, repos: set[str] | None = None
    ) -> None:
        self.value = None if numbers is None and by_repo is None else set(numbers or ()) | {n for _, n in by_repo or ()}
        self.by_repo = frozenset(by_repo or ())
        self.repos = frozenset(repos or ())

    def open_prs(self) -> OpenPrs | None:
        return None if self.value is None else OpenPrs(frozenset(self.value), self.by_repo, self.repos)


class FakeTasks:
    """TaskContainers port: `unlogged` holds the containers whose last line the log store lacks."""

    def __init__(self, containers: list[TaskContainer]) -> None:
        self.items = {c.container_id: c for c in containers}
        self.unlogged: set[str] = set()
        self.holds: dict[str, str] = {}  # container -> protected data it wrote
        self.removed: list[str] = []

    def containers(self) -> list[TaskContainer]:
        return list(self.items.values())

    def writable_bytes(self, container_id: str) -> int:
        return 675

    def protected_file(self, container_id: str) -> str | None:
        return self.holds.get(container_id)

    def logs_kept(self, container_id: str) -> bool:
        return container_id not in self.unlogged

    def remove(self, container_id: str) -> bool:
        self.removed.append(self.items.pop(container_id).name)
        return True


class FakeContents:
    """TreeContentsStore port: trees in `fails` cannot be listed."""

    def __init__(self, fails: set[str] | None = None) -> None:
        self.fails = fails or set()
        self.recorded: list[str] = []
        self.discarded: list[str] = []
        self.on_record = lambda tree: None  # hook: runs while a tree is listed

    def discard(self, contents: TreeContents) -> None:
        self.discarded.append(contents.files_list)

    def record(self, tree: str, run_id: str) -> TreeContents:
        if tree in self.fails:
            raise EvidenceNotSavedError("cannot be listed")
        self.recorded.append(tree)
        self.on_record(tree)
        return TreeContents(files_list=f"/lists/{run_id}", files=1, bytes=1)


class FakeEvidence:
    """EvidenceStore port: records what was saved; trees in `fails` cannot be saved."""

    def __init__(self, fails: set[str] | None = None) -> None:
        self.fails = fails or set()
        self.saved: list[str] = []

    def save(self, tree: str) -> str | None:
        if tree in self.fails:
            raise EvidenceNotSavedError("no space")
        self.saved.append(tree)
        return f"/evidence{tree}"


class FakeCustody:
    """SourceCustody port: trees in `work` hold unpreserved work, trees in `unknown` cannot be observed."""

    def __init__(self, work: dict[str, str] | None = None, unknown: set[str] | None = None) -> None:
        self.work = work or {}
        self.unknown = unknown or set()
        self.asked: list[str] = []

    def unpreserved_work(self, path: str) -> str | None:
        from node_retention.domain.errors import SourceCustodyUnknownError

        self.asked.append(path)
        if path in self.unknown:
            raise SourceCustodyUnknownError(f"cannot walk {path}")
        return self.work.get(path)


class FakeProvenance:
    """TreeProvenanceProbe port: by default every tree holds a repository; `by_path` overrides, `unknown` fails."""

    def __init__(self, by_path: dict[str, TreeProvenance] | None = None, unknown: set[str] | None = None) -> None:
        self.by_path = by_path or {}
        self.unknown = unknown or set()
        self.default = TreeProvenance(has_repository=True, has_lockfile=False)

    def inspect(self, path: str) -> TreeProvenance:
        from node_retention.domain.errors import SourceCustodyUnknownError

        if path in self.unknown:
            raise SourceCustodyUnknownError(f"cannot walk {path}")
        return self.by_path.get(path, self.default)


class FakeServices:
    def __init__(self, refs: set[str] | None = None, registry_digests: set[str] | None = None) -> None:
        self.value = (
            None if refs is None else ServiceImages(refs=frozenset(refs), registry_digests=frozenset(registry_digests or ()))
        )

    def service_images(self) -> ServiceImages | None:
        return self.value


class FakeIoPressure:
    def __init__(self, *readings: float | None) -> None:
        self.readings = list(readings) or [0.0]
        self.waits: list[float] = []

    def full_avg10(self) -> float | None:
        return self.readings.pop(0) if len(self.readings) > 1 else self.readings[0]

    def settle(self, seconds: float) -> None:
        self.waits.append(seconds)


class FakePublisher:
    def __init__(self) -> None:
        self.files: dict[str, str] = {}

    def publish(self, name: str, text: str) -> None:
        self.files[name] = text


class FakeClock:
    def __init__(self, at: float = NOW) -> None:
        self.at = at

    def now(self) -> float:
        return self.at


LIST_FILE = Path(__file__).resolve().parents[2] / "shared" / "protected_data.json"
PROTECTED = read_protected_data(LIST_FILE).data


def make_settings(tmp: Path, **overrides: object) -> Settings:
    values: dict[str, object] = {
        "host": "node-a",
        "protected_data_file": LIST_FILE,
        "home": Path("/h"),
        "ci_root": Path("/h/ci"),
        "state_dir": tmp / "state",
        "ledger_path": tmp / "ledger.jsonl",
        "cache_roots": [Path("/h/.cache")],
        "cache_units": [Path("/h/ci/uv-cache")],
        "root_free_floor_gib": 8.0,
        "cache_budget_gib": 6.0,
    }
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


__all__ = [
    "DAY",
    "DOCKER_DEV",
    "GIB",
    "HOUR",
    "LIST_FILE",
    "NOW",
    "PROTECTED",
    "ROOT_DEV",
    "SHM_DEV",
    "FakeClock",
    "FakeDocker",
    "FakeFs",
    "FakeIoPressure",
    "FakeJobs",
    "FakeLedger",
    "FakeProcs",
    "FakePrs",
    "FakePublisher",
    "FakeServices",
    "make_settings",
]
