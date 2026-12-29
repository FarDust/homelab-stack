"""Tagged images that nothing uses: every keep rule, the pressure ages, and the exact removal."""

from __future__ import annotations

import json
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from node_retention.adapters.docker_images import TaggedImages
from node_retention.adapters.io_pressure import ProcIoPressure
from node_retention.adapters.service_images import ServiceImagesFile
from node_retention.application import image_use
from node_retention.application.applying import Applier
from node_retention.application.image_retention import UnusedImagePolicy
from node_retention.application.metrics import APPLY_FILE
from node_retention.application.planning import Planner, Ports
from node_retention.domain.errors import ImageLookupError
from node_retention.domain.images import ImageRecord, ServiceImages
from node_retention.domain.models import Manifest, Outcome, Plan
from tests.fakes import (
    DAY,
    GIB,
    HOUR,
    NOW,
    ROOT_DEV,
    FakeClock,
    FakeDocker,
    FakeFs,
    FakeIoPressure,
    FakeJobs,
    FakeLedger,
    FakeProcs,
    FakePublisher,
    FakeServices,
    make_settings,
)


def iid(n: int) -> str:
    return f"sha256:{n:064x}"


def image(n: int, *tags: str, age_d: float = 30, digest: bool = True) -> ImageRecord:
    repo = tags[0].rsplit(":", 1)[0]
    return ImageRecord(
        image_id=iid(n),
        tags=tags,
        digests=(f"{repo}@sha256:{n:064x}",) if digest else (),
        size_bytes=GIB,
        placed_at=NOW - age_d * DAY,
    )


class World:
    def __init__(self, tmp: Path, *images: ImageRecord, used: float = 50.0, **settings: object) -> None:
        self.settings = make_settings(tmp, **settings)
        self.watch()
        self.fs = FakeFs(100 * GIB)
        self.fs.used = used
        self.docker = FakeDocker()
        self.docker.tagged = {i.image_id: i for i in images}
        self.docker.registry = {d for i in images for d in i.digests}
        self.services = FakeServices({"other/app:1@sha256:" + "f" * 64})
        self.io = FakeIoPressure()
        self.ledger = FakeLedger()
        self.procs = FakeProcs()

    def watch(self, days: float = 60, seen: dict[str, float] | None = None) -> None:
        """The guard has watched the node without a break for `days`."""
        use = image_use.ImageUse(since=NOW - days * DAY, updated=NOW - 600, seen=seen or {})
        self.settings.state_dir.mkdir(parents=True, exist_ok=True)
        (self.settings.state_dir / image_use.STATE_NAME).write_text(use.model_dump_json(), encoding="utf-8")

    def ports(self) -> Ports:
        return Ports(
            fs=self.fs, procs=self.procs, docker=self.docker, clock=FakeClock(), jobs=FakeJobs(self.ledger),
            services=self.services, pressure=self.io,
        )  # fmt: skip

    def plan(self) -> Plan:
        return Planner(self.settings, self.ports()).build()

    def chosen(self) -> list[str]:
        return [c.image_refs[0] for c in self.plan().candidates if c.action == "docker_image_remove"]

    def reason(self, tag: str) -> str:
        return next(s.reason for s in self.plan().skipped if s.path == f"docker:image:{tag}")

    def apply(self) -> Manifest:
        return Applier(self.settings, self.ports(), self.ledger, FakePublisher()).apply(self.plan(), "r1", 1)


def test_an_old_image_nothing_uses_is_removed_and_its_tags_and_digest_are_in_the_manifest(tmp_path: Path) -> None:
    w = World(tmp_path, image(1, "rust:1.88", "rust:old"))
    entry = w.apply().entries[0]
    assert entry.outcome is Outcome.DELETED and w.docker.calls == ["image-remove:rust:1.88"]
    saved = json.loads((w.settings.state_dir / "manifest-r1.json").read_text(encoding="utf-8"))
    assert saved["entries"][0]["candidate"]["image_refs"] == ["rust:1.88", "rust:old"]
    assert saved["entries"][0]["candidate"]["image_digests"] == [f"rust@{iid(1)}"]
    assert w.io.waits == [5.0]


def test_age_gate_is_shorter_only_under_disk_pressure(tmp_path: Path) -> None:
    images = (image(1, "a:1", age_d=5), image(2, "b:1", age_d=2))
    assert World(tmp_path, *images, used=84.9).chosen() == []
    assert World(tmp_path, *images, used=85.0).chosen() == ["a:1"]


def test_retained_tags_always_stay_even_when_the_settings_name_other_globs(tmp_path: Path) -> None:
    images = (image(1, "a:1", "a:retained-1234"), image(2, "ghcr.io/x/open-webui:0.6"), image(3, "c:1"))
    w = World(tmp_path, *images, image_keep_globs=["*open-webui*"])
    assert w.chosen() == ["c:1"]
    assert "retained" in w.reason("a:1") and "open-webui" in w.reason("ghcr.io/x/open-webui:0.6")


def test_container_images_and_local_builds_stay(tmp_path: Path) -> None:
    w = World(tmp_path, image(1, "a:1"), image(2, "local/sdk:1", digest=False))
    w.docker.in_use = {iid(1)}
    assert w.chosen() == [] and "no registry digest" in w.reason("local/sdk:1")


@pytest.mark.parametrize("ref", ["reg/app:7@" + iid(9), "reg/app:9@" + iid(1), "docker.io/reg/app:7"])
def test_images_of_service_specs_stay_by_digest_or_by_tag(tmp_path: Path, ref: str) -> None:
    w = World(tmp_path, image(1, "reg/app:7"))
    w.services = FakeServices({ref})
    assert w.chosen() == [] and "service release" in w.reason("reg/app:7")


def test_unknown_facts_keep_every_image(tmp_path: Path) -> None:
    w = World(tmp_path, image(1, "a:1"))
    w.services = FakeServices(None)
    assert w.chosen() == [] and "feed is missing or stale" in w.reason("a:1")
    w = World(tmp_path, image(1, "a:1").model_copy(update={"placed_at": None}))
    assert w.chosen() == [] and "cannot be read" in w.reason("a:1")
    w = World(tmp_path, image(1, "a:1"))
    w.docker.registry = set()
    assert w.chosen() == [] and "not confirmed" in w.reason("a:1")


def test_the_feed_confirms_digests_this_node_cannot_ask_for(tmp_path: Path) -> None:
    w = World(tmp_path, image(1, "private/a:1"))
    w.docker.registry = set()
    w.services = FakeServices({"x:1"}, {f"private/a@{iid(1)}"})
    assert w.chosen() == ["private/a:1"] and w.docker.registry_asked == []


def test_a_queued_or_running_job_that_names_the_image_keeps_it(tmp_path: Path) -> None:
    w = World(tmp_path, image(1, "ghcr.io/x/uv:0.9"), image(2, "b:1"))
    w.ledger.job_rows = [
        {"event": "deferred", "id": "j1", "what": "tests in uv:0.9"},
        {"event": "start", "id": "j2", "what": "b:1", "pid": 5},
        {"event": "end", "id": "j2", "pid": 5},
    ]
    assert w.chosen() == ["b:1"] and "unfinished job" in w.reason("ghcr.io/x/uv:0.9")


def test_recent_use_under_a_container_restarts_the_age(tmp_path: Path) -> None:
    w = World(tmp_path, image(1, "a:1"))
    w.watch(seen={iid(1): NOW - 2 * DAY})
    assert w.chosen() == [] and "48.0 h ago" in w.reason("a:1")


def test_planning_writes_nothing(tmp_path: Path) -> None:
    w = World(tmp_path, image(1, "a:1"))
    before = {p: p.read_bytes() for p in w.settings.state_dir.iterdir()}
    w.plan()
    assert {p: p.read_bytes() for p in w.settings.state_dir.iterdir()} == before


def test_a_short_lost_or_interrupted_watch_keeps_every_image(tmp_path: Path) -> None:
    w = World(tmp_path, image(1, "a:1"), used=97)
    w.watch(days=2.9)
    assert w.chosen() == [] and "not known for the whole gate" in w.reason("a:1")
    state = w.settings.state_dir / image_use.STATE_NAME
    for broken in ("{", '{"a": 1.0}'):
        state.write_text(broken, encoding="utf-8")
        assert w.chosen() == []
    state.unlink()
    assert w.chosen() == []
    w.watch(days=3)
    assert w.chosen() == ["a:1"]


def test_a_record_written_after_the_plan_started_still_counts(tmp_path: Path) -> None:
    w = World(tmp_path, image(1, "a:1"))
    use = image_use.ImageUse(since=NOW - 60 * DAY, updated=NOW + 300, seen={})
    (w.settings.state_dir / image_use.STATE_NAME).write_text(use.model_dump_json(), encoding="utf-8")
    ports = replace(w.ports(), clock=FakeClock(NOW + 600))
    policy = UnusedImagePolicy(w.settings, ports, [], NOW, pressure=True)
    assert [c.image_refs for c in policy.candidates()] == [["a:1"]]


def test_an_image_seen_after_planning_stays(tmp_path: Path) -> None:
    w = World(tmp_path, image(1, "a:1"))
    plan = w.plan()
    image_use.record(w.settings, {iid(1)}, NOW)
    entry = Applier(w.settings, w.ports(), w.ledger, FakePublisher()).apply(plan, "retention-apply", 1, what="retention-apply").entries[0]
    assert entry.outcome is Outcome.SKIPPED_RECENT and "since the plan" in entry.detail
    (w.settings.state_dir / image_use.STATE_NAME).unlink()
    again = Applier(w.settings, w.ports(), w.ledger, FakePublisher()).apply(plan, "retention-apply", 2, what="retention-apply")
    assert again.entries[0].outcome is Outcome.SKIPPED_RECENT


def test_sightings_outlive_a_long_age_gate(tmp_path: Path) -> None:
    w = World(tmp_path, image_unused_days=180)
    w.watch(days=300, seen={iid(1): NOW - 91 * DAY})
    image_use.record(w.settings, set(), NOW)
    use = image_use.load(w.settings)
    assert use and iid(1) in use.seen


def test_two_failures_in_a_row_end_the_image_removals(tmp_path: Path) -> None:
    w = World(tmp_path, *(image(n, f"a:{n}") for n in range(1, 5)))
    tried: list[str] = []

    def fail(image_id: str) -> None:
        tried.append(image_id)
        raise ImageLookupError("no answer")

    w.docker.on_remove_image = fail
    entries = w.apply().entries
    assert len(tried) == 2 and [e.outcome for e in entries] == [Outcome.FAILED] * 4
    assert entries[-1].detail.startswith("not tried")


def test_the_watch_continues_over_short_gaps_and_restarts_after_long_ones(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.watch(days=5, seen={iid(1): NOW - DAY})
    image_use.record(w.settings, {iid(2)}, NOW)
    use = image_use.load(w.settings)
    assert use and use.since == NOW - 5 * DAY and use.seen == {iid(1): NOW - DAY, iid(2): NOW}
    image_use.record(w.settings, set(), NOW + 3 * HOUR)
    use = image_use.load(w.settings)
    assert use and use.since == NOW + 3 * HOUR and iid(1) in use.seen


@pytest.mark.parametrize("text", ["docker run rust", f"img@{iid(1)}", f"docker run {1:064x}"])
def test_a_job_may_name_the_image_by_repository_digest_or_id(tmp_path: Path, text: str) -> None:
    w = World(tmp_path, image(1, "rust:latest"))
    w.ledger.job_rows = [{"event": "start", "id": "j", "what": text, "pid": 5}, {"event": "note", "id": "j", "pid": 9}]
    w.procs = FakeProcs(alive={5})
    assert w.chosen() == [] and "unfinished job" in w.reason("rust:latest")


def test_a_local_alias_of_a_pulled_image_keeps_it(tmp_path: Path) -> None:
    w = World(tmp_path, image(1, "rust:1", "build-base:local"))
    assert w.chosen() == [] and "for every tag" in w.reason("rust:1")


def test_one_image_in_an_unknown_state_does_not_stop_the_run(tmp_path: Path) -> None:
    w = World(tmp_path, image(1, "a:1", age_d=40), image(2, "b:1"))

    def fail(image_id: str) -> None:
        if image_id == iid(1):
            raise ImageLookupError("no answer")

    w.docker.on_remove_image = fail
    assert [e.outcome for e in w.apply().entries] == [Outcome.FAILED, Outcome.DELETED]


def test_only_a_full_run_reports_that_docker_was_cleaned(tmp_path: Path) -> None:
    w = World(tmp_path, used=93)
    for what, published in (("retention-shm-gc", False), ("retention-apply", True)):
        pub = FakePublisher()
        Applier(w.settings, w.ports(), w.ledger, pub).apply(w.plan(), what, 1, what=what)
        assert (APPLY_FILE in pub.files) is published
    assert 'node_retention_apply_docker_used_percent{host="node-a"} 93.00' in pub.files[APPLY_FILE]


def test_image_sizes_do_not_count_toward_the_root_floor(tmp_path: Path) -> None:
    w = World(tmp_path, image(1, "a:1"))
    w.fs.devices["/var/lib/docker"] = ROOT_DEV
    w.fs.root_free = 0
    plan = w.plan()
    assert [c.action for c in plan.candidates] == ["docker_image_remove"] and plan.root_reclaimable_bytes == 0


def test_run_stops_while_io_is_saturated_or_unknown(tmp_path: Path) -> None:
    w = World(tmp_path, image(1, "a:1", age_d=40), image(2, "b:1"), image(3, "c:1", age_d=20))
    w.io = FakeIoPressure(30.0, 30.1, None)
    outcomes = [e.outcome for e in w.apply().entries]
    assert outcomes == [Outcome.DELETED, Outcome.SKIPPED_IO_PRESSURE, Outcome.SKIPPED_IO_PRESSURE]


def test_use_that_starts_after_the_plan_keeps_the_image(tmp_path: Path) -> None:
    w = World(tmp_path, image(1, "a:1"))
    w.docker.on_remove_image = lambda i: w.docker.in_use.add(i)
    assert w.apply().entries[0].outcome is Outcome.SKIPPED_RECENT
    w = World(tmp_path, image(1, "a:1"))
    plan = w.plan()
    w.services = FakeServices({"a:1"})
    done = Applier(w.settings, w.ports(), w.ledger, FakePublisher()).apply(plan, "r2", 1)
    assert done.entries[0].outcome is Outcome.SKIPPED_RECENT and w.docker.calls == []


def test_build_cache_age_follows_disk_pressure(tmp_path: Path) -> None:
    for used, hours in ((50.0, 168), (97.0, 24)):
        w = World(tmp_path, used=used)
        w.docker.cache = GIB
        w.apply()
        assert w.docker.calls == [f"builder:{hours}"]


def test_protected_image_drift_blocks_the_removal(tmp_path: Path) -> None:
    w = World(tmp_path, image(1, "a:1"), protected_image_refs={"keep:1": iid(7)})
    assert w.chosen() == []


# --- adapters ---------------------------------------------------------------------------------------------------


class Daemon:
    """A small Docker CLI: images by id with tags and digests."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, images: dict[str, tuple[list[str], list[str]]]) -> None:
        self.images = images
        self.refuse: set[str] = set()
        self.calls: list[list[str]] = []
        monkeypatch.setattr(subprocess, "run", self.run)

    def _find(self, ref: str) -> str | None:
        return next((i for i, (t, d) in self.images.items() if ref == i or ref in t or ref in d), None)

    def run(self, argv: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        args = argv[1:]
        self.calls.append(args)
        out, err, code = "", "", 0
        if args[:2] == ["image", "ls"]:
            out = "\n".join(self.images)
        elif args[:2] == ["image", "inspect"]:
            for ref in args[4:]:
                found = self._find(ref)
                if found is None:
                    err, code = err + f"Error response from daemon: No such image: {ref}\n", 1
                    continue
                tags, digests = self.images[found]
                row = {"Id": found, "RepoTags": tags, "RepoDigests": digests, "Size": 5, "LastTagTime": "0001-01-01T00:00:00Z"}
                out += json.dumps(row) + "\n"
        elif args[:2] == ["image", "rm"]:
            assert "-f" not in args and "--force" not in args
            found = self._find(args[-1])
            by_id = found == args[-1]
            tags, digests = self.images.get(found or "", ([], []))
            repos = {tag.rsplit(":", 1)[0] for tag in tags} | {digest.split("@")[0] for digest in digests}
            if by_id and (len(repos) > 1 or len(self.images[found][0]) > 1 or found in self.refuse):
                err, code = "Error response from daemon: conflict: unable to delete", 1
            elif by_id:
                del self.images[found]
            elif found is None or args[-1] in self.refuse:
                err, code = "Error response from daemon: conflict: container is using it", 1
            else:
                tags, digests = self.images[found]
                (tags if args[-1] in tags else digests).remove(args[-1])
                repos = {t.rsplit(":", 1)[0] for t in tags}
                if not repos:
                    digests[:] = [d for d in digests if d.split("@")[0] != args[-1].rsplit(":", 1)[0]]
                if not tags and not digests:
                    del self.images[found]
        elif args[:2] == ["image", "tag"]:
            self.images[args[2]][0].append(args[3])
        return subprocess.CompletedProcess(argv, code, out, err)


def adapter(root: Path) -> TaggedImages:
    return TaggedImages("docker", 5, lambda: str(root))


def test_inventory_reads_the_arrival_from_dockers_own_store_and_drops_vanished_images(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "image/overlay2/imagedb/content/sha256"
    store.mkdir(parents=True)
    (store / iid(1)[7:]).write_text("{}")
    d = Daemon(monkeypatch, {iid(1): (["a:1"], []), iid(2): (["b:1"], []), iid(3): ([], [])})
    rows = {r.image_id: r for r in adapter(tmp_path).tagged()}
    assert set(rows) == {iid(1), iid(2)}
    assert rows[iid(1)].placed_at == (store / iid(1)[7:]).stat().st_mtime and rows[iid(2)].placed_at is None
    listed = "\n".join(d.images)
    real = d.run

    def vanished(argv: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        if argv[1:3] == ["image", "ls"]:
            return subprocess.CompletedProcess(argv, 0, listed + "\n" + iid(4), "")
        return real(argv, **kw)

    monkeypatch.setattr(subprocess, "run", vanished)
    assert {r.image_id for r in adapter(tmp_path).tagged()} == {iid(1), iid(2)}


def test_removal_takes_every_tag_then_foreign_digests(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    d = Daemon(monkeypatch, {iid(1): (["a:1", "b:1"], [f"a@{iid(5)}", f"b@{iid(5)}"])})
    assert adapter(tmp_path).remove(iid(1), ["a:1", "b:1"], lambda _: False) is True
    assert d.images == {}


def test_a_refused_removal_gives_the_tags_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    d = Daemon(monkeypatch, {iid(1): (["a:1", "a:2"], [f"a@{iid(5)}"])})
    d.refuse = {iid(1)}
    assert adapter(tmp_path).remove(iid(1), ["a:1", "a:2"], lambda _: False) is False
    assert sorted(d.images[iid(1)][0]) == ["a:1", "a:2"]


def test_new_tags_or_a_container_stop_the_removal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    d = Daemon(monkeypatch, {iid(1): (["a:1", "a:retained-9"], [])})
    assert adapter(tmp_path).remove(iid(1), ["a:1"], lambda _: False) is False
    assert adapter(tmp_path).remove(iid(1), ["a:1", "a:retained-9"], lambda _: True) is False
    assert not any(c[:2] == ["image", "rm"] for c in d.calls)


def test_a_tag_that_moves_during_the_removal_is_left_alone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    d = Daemon(monkeypatch, {iid(1): (["app:ci"], [])})

    def moved(_: str) -> bool:
        d.images[iid(1)][0].remove("app:ci")
        d.images[iid(2)] = (["app:ci"], [])
        return False

    assert adapter(tmp_path).remove(iid(1), ["app:ci"], moved) is False
    assert d.images[iid(2)] == (["app:ci"], [])


def test_a_tag_lost_in_a_timed_out_call_is_given_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    d = Daemon(monkeypatch, {iid(1): (["a:1", "a:2"], ["a@" + iid(9)])})

    def run(argv: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        done = d.run(argv, **kw)
        if argv[1:3] == ["image", "rm"]:
            raise subprocess.TimeoutExpired(argv, 5)
        return done

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(ImageLookupError, match="image rm"):
        adapter(tmp_path).remove(iid(1), ["a:1", "a:2"], lambda _: False)
    assert sorted(d.images[iid(1)][0]) == ["a:1", "a:2"]


def test_an_unreadable_name_is_reported_and_never_overwritten(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    d = Daemon(monkeypatch, {iid(1): (["a:1", "a:2", "a:3"], ["a@" + iid(9)])})
    d.refuse = {iid(1)}

    def run(argv: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        if argv[1:3] == ["image", "inspect"] and argv[-1] == "a:1":
            return subprocess.CompletedProcess(argv, 1, "", "Error response from daemon: internal error")
        return d.run(argv, **kw)

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(ImageLookupError, match=r"could not be restored: a:1$"):
        adapter(tmp_path).remove(iid(1), ["a:1", "a:2", "a:3"], lambda _: False)
    assert sorted(d.images[iid(1)][0]) == ["a:2", "a:3"]


def test_registry_questions_share_one_time_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    clock = iter(range(0, 10_000, 200))
    monkeypatch.setattr("node_retention.adapters.docker_images.time.monotonic", lambda: float(next(clock)))
    d = Daemon(monkeypatch, {})
    images = adapter(tmp_path)
    for n in range(5):
        images.registry_has(f"a@{iid(n)}")
    assert len(d.calls) == 2


def test_registry_question_never_raises_and_only_takes_digests(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def boom(*_: object, **__: object) -> None:
        raise subprocess.TimeoutExpired("docker", 1)

    monkeypatch.setattr(subprocess, "run", boom)
    assert adapter(tmp_path).registry_has(f"a@{iid(1)}") is False
    assert adapter(tmp_path).registry_has("a:1") is False


def test_feed_file_is_unknown_unless_complete_and_fresh(tmp_path: Path) -> None:
    path = tmp_path / "images.json"
    good = {"schema_version": 1, "generated_at": "2033-05-18T03:00:00Z", "service_refs": ["a:1"], "registry_digests": []}
    feed = ServiceImagesFile(path, 6 * HOUR, FakeClock())
    assert feed.service_images() is None
    path.write_text(json.dumps(good))
    assert feed.service_images() == ServiceImages(refs=frozenset({"a:1"}))
    for bad in ({"generated_at": "2033-05-17T03:00:00Z"}, {"service_refs": []}, {"schema_version": 2}):
        path.write_text(json.dumps(good | bad))
        assert feed.service_images() is None


def test_io_pressure_reads_the_full_line(tmp_path: Path) -> None:
    psi = tmp_path / "io"
    psi.write_text("some avg10=40.88 avg60=1.00 avg300=1.00 total=1\nfull avg10=3.10 avg60=1.00 avg300=1.00 total=1\n")
    assert ProcIoPressure(psi).full_avg10() == 3.1
    assert ProcIoPressure(tmp_path / "gone").full_avg10() is None
