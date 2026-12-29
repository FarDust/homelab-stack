"""Pure helpers of the retention rules."""

from __future__ import annotations

import posixpath
import re
from collections.abc import Callable
from dataclasses import dataclass
from fnmatch import fnmatch

IMAGE_ID = re.compile(r"^sha256:[0-9a-f]{64}$")
PID_DIR = re.compile(r"^\d{8}T\d{6}Z-(?P<pid>\d+)$")
PYTEST_RUN_DIR = re.compile(r"^run-(?P<pid>\d+)-[A-Za-z0-9_]+$")


def matches_any(path: str, globs: list[str]) -> bool:
    return any(fnmatch(path, g) for g in globs)


def name_matches_any(name: str, globs: list[str]) -> bool:
    return any(fnmatch(name, g) for g in globs)


def job_pid(dir_name: str) -> int | None:
    """PID encoded in an agent-job directory name (`<UTC stamp>-<pid>`), if any."""
    match = PID_DIR.match(dir_name)
    return int(match.group("pid")) if match else None


LABELLED_PID = re.compile(r"^[A-Za-z][A-Za-z0-9_.]*-(?P<pid>\d{5,7})(?:-.+)?$")
PID_MAX = 4_194_304  # the Linux ceiling of `kernel.pid_max`


def stray_name_pid(dir_name: str) -> int | None:
    """Pid of a scratch directory named `<label>-<pid>` or `<label>-<pid>-<suffix>` (5 to 7 digits up to `pid_max`).

    The pid must directly follow the label, so a digit run elsewhere in a name is not read as one. It is only a hint
    that the creator may be gone: the caller still applies the idle window, the open-file, mount and running-job
    checks and Git custody. A pid of another pid namespace reads as gone here, which the idle window and the process
    scan of the host still guard.
    """
    match = LABELLED_PID.match(dir_name)
    if match is None:
        return None
    pid = int(match.group("pid"))
    return pid if 0 < pid <= PID_MAX else None


def pytest_run_pid(dir_name: str) -> int | None:
    """PID encoded in a pytest owned-scratch directory name (`run-<pid>-<random>`), if any."""
    match = PYTEST_RUN_DIR.match(dir_name)
    return int(match.group("pid")) if match else None


def is_within(path: str, other: str) -> bool:
    """True when `path` equals `other` or lies below it."""
    return path == other or path.startswith(other.rstrip("/") + "/")


def in_use(path: str, held: set[str]) -> bool:
    """True when any held path (open file, cwd, container bind source) is `path` or lies inside it.

    A held path that merely contains `path` (a worker's cwd at the parent directory, a monitoring
    container that bind-mounts `/` or `/tmp`) does not show that `path` itself is in use.
    """
    return any(is_within(h, path) for h in held)


def overlaps(path: str, other: str) -> bool:
    """True when either path lies at or below the other."""
    return is_within(path, other) or is_within(other, path)


def contains_mount(path: str, mount_points: set[str]) -> bool:
    """True when a mount point is `path` or lies below it: removing it would cross into another filesystem."""
    return any(is_within(m, path) for m in mount_points)


# Job-ledger events after which a job no longer runs. Every other last event (start, deferred, note) means
# the job may still be running or about to create its scratch.
FINISHED_EVENTS = frozenset({"end", "refused"})
JOB_PATH_FIELDS = ("where_fs", "where", "workdir", "tmpdir")
# `LANES_WHO` defaults that name no lane: every job without a lane id shared them, so one waiting job kept every
# other job's trees. They are not owners.
PLACEHOLDER_LANES = frozenset({"unspecified", ""})
# A PR number in a directory name or a ledger `what` text (`pr201-3c9b623`, `PR #201`, `pr-201`).
PR_NUMBER = re.compile(r"(?i)(?<![a-z0-9])pr[-_ #]{0,2}(\d{1,6})(?!\d)")


# `owner/name#12`, the way GitHub writes a PR of a named repository.
_QUALIFIED_PR = re.compile(r"(?<![\w./-])([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(\d{1,6})(?!\d)")


@dataclass(frozen=True)
class PrRef:
    """A PR that a directory name or a ledger text refers to; `repo` is lower-case `owner/name`, None when unknown.

    `repo` may be a repository that the feed does not cover. `OpenPrs.is_open` then goes by the number alone.
    """

    number: int
    repo: str | None = None


@dataclass(frozen=True)
class OpenPrs:
    """Open PRs of the feed. `repos` are the repositories it covers, so a PR of one of them that is absent is closed."""

    numbers: frozenset[int]
    by_repo: frozenset[tuple[str, int]] = frozenset()
    repos: frozenset[str] = frozenset()

    def is_open(self, ref: PrRef) -> bool:
        """Whether `ref` may be open: exact for a covered repository, by number alone otherwise."""
        if ref.repo is not None and ref.repo in self.repos:
            return (ref.repo, ref.number) in self.by_repo
        return ref.number in self.numbers


def _covered_repo(token: str, repos: frozenset[str]) -> str | None:
    """The covered repository a token names: `owner/name`, or a bare name that exactly one covered repository has."""
    token = token.lower()
    if token in repos:
        return token
    matches = [repo for repo in repos if repo.split("/", 1)[1] == token]
    return matches[0] if len(matches) == 1 else None


def pr_refs(text: str, repos: frozenset[str], repo: str | None = None) -> set[PrRef]:
    """PRs that a name or a ledger text refers to.

    The repository is `repo` (the ledger row's own field), `owner/name#12`, or everything before the first number when
    that is exactly a repository name in `repos`: `<repo>-pr12-<sha>`, `<repo> PR #12`. Any other prefix
    (`review-of-<repo>-pr12`) leaves the repository unknown, because a word of free text proves nothing. A repository that
    the row or `owner/name#12` names and `repos` lacks is kept as named: it is another PR than the same number elsewhere.
    """
    row_repo = (_covered_repo(repo, repos) or repo.lower()) if repo else None
    refs: set[PrRef] = set()
    for match in _QUALIFIED_PR.finditer(text):
        refs.add(PrRef(int(match.group(2)), _covered_repo(match.group(1), repos) or match.group(1).lower()))
    for match in PR_NUMBER.finditer(text):
        named = _covered_repo(text[: match.start()].strip(" -_"), repos)
        refs.add(PrRef(int(match.group(1)), named or row_repo))
        if row_repo is not None:
            refs.add(PrRef(int(match.group(1)), row_repo))  # the name and the row may disagree: an open PR of either counts
    return refs


def parse_job_record(text: str) -> tuple[str | None, int | None]:
    """(who, creating pid) of a gate `.agent-job` record: `who=<lane> id=<id> created=<ts>` then `<pid> <start>`."""
    lines = text.splitlines()
    who = None
    if lines:
        match = re.search(r"(?:^|\s)who=(\S+)", lines[0])
        who = match.group(1) if match else None
    pid = None
    if len(lines) > 1:
        first = lines[1].split()
        if first and first[0].isdigit():
            pid = int(first[0])
    return who, pid


def running_job_paths(rows: list[dict[str, object]], is_alive: Callable[[int], bool]) -> set[str]:
    """Absolute paths named by ledger jobs that may still run.

    A job runs when its last row (by `id`) is not an end or refused row and its pid is alive or unknown. A
    reused pid keeps a finished job protected, which errs on the safe side.
    """
    last: dict[str, dict[str, object]] = {}
    for row in rows:
        job_id = row.get("id")  # notes and host rows carry no id: they name no job
        if isinstance(job_id, str) and job_id:
            last[job_id] = row
    held: set[str] = set()
    for row in last.values():
        if row.get("event") in FINISHED_EVENTS:
            continue
        pid = row.get("pid")
        if isinstance(pid, int) and not is_alive(pid):
            continue
        for field in JOB_PATH_FIELDS:
            value = row.get(field)
            if isinstance(value, str) and value.startswith("/"):
                held.add(posixpath.normpath(value))
    return held


def unfinished_job_texts(rows: list[dict[str, object]], is_alive: Callable[[int], bool]) -> list[str]:
    """Every text of the jobs that run or wait for admission: they may name an image they are about to start."""
    last: dict[str, list[dict[str, object]]] = {}
    for row in rows:
        job_id = row.get("id")
        # A note may come from another, finished process; it says nothing about the job.
        if isinstance(job_id, str) and job_id and row.get("event") != "note":
            last.setdefault(job_id, []).append(row)
    texts: list[str] = []
    for job in last.values():
        pid = job[-1].get("pid")
        if job[-1].get("event") in FINISHED_EVENTS or (isinstance(pid, int) and not is_alive(pid)):
            continue
        texts += [value for row in job for value in row.values() if isinstance(value, str)]
    return texts


def job_lanes(rows: list[dict[str, object]], is_alive: Callable[[int], bool]) -> tuple[set[str], set[str]]:
    """Return (every lane named by the ledger, lanes with a job running).

    A lane is active when the last row of one of its job ids is neither `end`, `refused` nor `deferred` and
    the row's pid is alive (or absent). A job waiting for admission holds no tree yet, so it does not keep the
    lane's idle trees: on 2026-11-25 deferred jobs of the shared lane `unspecified` kept 1.6 GB of ended trees
    in RAM while swap was full (docs/adr/node_disk_retention_adr.md, "Root floor on its own device").
    Placeholder lanes (`unspecified`) name no owner and are never returned as known lanes.
    """
    last: dict[str, dict[str, object]] = {}
    known: set[str] = set()
    for row in rows:
        who = row.get("who")
        if isinstance(who, str) and who and who not in PLACEHOLDER_LANES:
            known.add(who)
        job_id = row.get("id")
        # A note row (tree gc, reports) says nothing about whether the job still runs.
        if isinstance(job_id, str) and job_id and isinstance(who, str) and who and row.get("event") != "note":
            last[job_id] = row
    active: set[str] = set()
    for row in last.values():
        if row.get("event") in FINISHED_EVENTS or row.get("event") == "deferred":
            continue
        pid = row.get("pid")
        if isinstance(pid, int) and not is_alive(pid):
            continue
        if str(row["who"]) in PLACEHOLDER_LANES:
            continue
        active.add(str(row["who"]))
    return known, active


def lane_of(tree_name: str, known: set[str]) -> str | None:
    """Lane that owns a tree named `<lane>-<rest>`: the longest known lane name that prefixes it."""
    best = None
    for lane in known:
        if tree_name.startswith(lane + "-") and (best is None or len(lane) > len(best)):
            best = lane
    return best


# Dart/Flutter build output: both names are rebuilt from the sources and `pubspec.lock`.
PROJECT_FILES = ("pubspec.yaml", "pubspec.lock")
OUTPUT_NAMES = ("build", ".dart_tool")
# Release products stay: each Android module's outputs tree (APK, AAB, R8 mapping), packages built elsewhere, and the
# symbols and obfuscation maps without which a released package's crash traces cannot be read.
KEPT_ARTIFACT_PATTERNS = ("*.apk", "*.aab", "*.apk.idsig", "*.ipa", "*.symbols", "mapping.txt", "*obfuscat*.json")


def is_kept_artifact(relative: str, *, is_dir: bool) -> bool:
    """True for a path (relative to the project, e.g. `build/app/outputs`) that build output pruning leaves alone."""
    parts = relative.split("/")
    if is_dir:
        return len(parts) == 3 and parts[0] == "build" and parts[2] == "outputs"
    return name_matches_any(parts[-1].lower(), list(KEPT_ARTIFACT_PATTERNS))
