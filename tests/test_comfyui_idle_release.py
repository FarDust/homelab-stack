"""ComfyUI idle model release, as decided in docs/adr/comfyui_idle_release_adr.md."""

from __future__ import annotations

import importlib.util
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "stacks/vision/configs/comfyui/idle_release.py"
STACK = yaml.safe_load((ROOT / "stacks/vision/generation.yml").read_text(encoding="utf-8"))

spec = importlib.util.spec_from_file_location("idle_release", SCRIPT)
idle_release = importlib.util.module_from_spec(spec)
sys.modules["idle_release"] = idle_release
spec.loader.exec_module(idle_release)

GIB = 1024**3


class FakeComfy:
    """A ComfyUI whose state the test sets."""

    def __init__(self) -> None:
        """Start idle with models loaded."""
        self.state = idle_release.Snapshot(0, "job-1", 20 * GIB)
        self.down = False
        self.releases = 0

    def snapshot(self):
        """Return the state or fail like an absent service."""
        if self.down:
            raise idle_release.ComfyUnavailable("down")
        return self.state

    def release(self) -> None:
        """Count the request."""
        self.releases += 1


@pytest.fixture
def rig():
    """Return (fake, policy, set_time) with a 600 s idle period, first poll done at t=0."""
    now = [0.0]
    fake = FakeComfy()
    policy = idle_release.IdleRelease(fake, 600, GIB, lambda: now[0])

    def at(seconds: float) -> bool:
        now[0] = seconds
        return policy.step()

    at(0)
    return fake, at


def test_releases_once_after_the_idle_period(rig) -> None:
    """Nothing before 600 s, one release at 600 s, none after the memory is gone."""
    fake, at = rig
    assert not at(599)
    assert at(600)
    fake.state = idle_release.Snapshot(0, "job-1", 0)
    assert not at(630)
    assert not at(5000)
    assert fake.releases == 1


def test_queued_work_and_finished_jobs_restart_the_idle_period(rig) -> None:
    """A running prompt or a job finished between polls both count as activity."""
    fake, at = rig
    fake.state = idle_release.Snapshot(1, "job-1", 20 * GIB)
    assert not at(700)
    fake.state = idle_release.Snapshot(0, "job-2", 20 * GIB)
    assert not at(730)
    assert not at(1329)
    assert at(1330)


def test_an_outage_restarts_the_idle_period(rig) -> None:
    """A ComfyUI that comes back is given a full idle period."""
    fake, at = rig
    fake.down = True
    with pytest.raises(idle_release.ComfyUnavailable):
        at(590)
    fake.down = False
    assert not at(620)
    assert fake.releases == 0


def test_a_failed_release_request_waits_a_full_period_again(rig, monkeypatch) -> None:
    """A /free call that fails is an outage too, not a reason to retry every poll."""
    fake, at = rig

    def fail() -> None:
        raise idle_release.ComfyUnavailable("down")

    with monkeypatch.context() as patch:
        patch.setattr(fake, "release", fail)
        with pytest.raises(idle_release.ComfyUnavailable):
            at(600)
    assert not at(630)
    assert at(1200)


def test_an_ineffective_release_is_reported_and_retried(rig, caplog) -> None:
    """Memory that stays allocated is an error in the log, retried one period later."""
    fake, at = rig
    assert at(600)
    assert not at(630)
    assert at(1200)
    assert "no effect" in caplog.text


@pytest.fixture
def server():
    """Serve canned ComfyUI answers and record POST bodies."""
    answers = {
        "/queue": {"queue_running": [], "queue_pending": [["x"]]},
        "/history?max_items=1": {"job-9": {}},
        "/system_stats": {"devices": [{"torch_vram_total": 5}]},
    }
    posts: list[tuple[str, dict]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            answer = answers[self.path]
            body = answer if isinstance(answer, bytes) else json.dumps(answer).encode()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:  # noqa: N802
            posts.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *args) -> None:
            """Keep the test output clean."""

    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_port}", answers, posts
    httpd.shutdown()
    httpd.server_close()


def test_http_client_reads_the_api_and_posts_free(server) -> None:
    """The adapter maps the real endpoint shapes."""
    url, _, posts = server
    client = idle_release.HttpComfy(url)
    assert client.snapshot() == idle_release.Snapshot(1, "job-9", 5)
    client.release()
    assert posts == [("/free", {"unload_models": True, "free_memory": True})]


def test_a_malformed_answer_never_looks_idle(server) -> None:
    """A missing queue field raises instead of reading as an empty queue."""
    url, answers, _ = server
    answers["/queue"] = {"queue_running": []}
    with pytest.raises(KeyError):
        idle_release.HttpComfy(url).snapshot()


def test_a_non_json_answer_is_reported_as_unavailable(server) -> None:
    """A proxy error page is an outage, not a crash."""
    url, answers, _ = server
    answers["/queue"] = b"<html>bad gateway</html>"
    with pytest.raises(idle_release.ComfyUnavailable):
        idle_release.HttpComfy(url).snapshot()


def test_main_survives_an_outage_and_writes_its_heartbeat(monkeypatch, tmp_path) -> None:
    """The loop keeps running, and stays healthy, while ComfyUI is away."""
    heartbeat = tmp_path / "heartbeat"
    for name, value in {
        "COMFY_URL": "http://127.0.0.1:1",
        "COMFY_IDLE_RELEASE_S": "600",
        "COMFY_IDLE_POLL_S": "30",
        "COMFY_IDLE_MIN_VRAM_MIB": "1024",
        "COMFY_IDLE_HEARTBEAT": str(heartbeat),
    }.items():
        monkeypatch.setenv(name, value)
    sleeps: list[float] = []

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        if len(sleeps) == 2:
            raise KeyboardInterrupt

    monkeypatch.setattr(idle_release.time, "sleep", sleep)
    with pytest.raises(KeyboardInterrupt):
        idle_release.main()
    assert sleeps == [30, 30]
    assert heartbeat.exists()


def test_an_unreachable_server_is_reported_as_unavailable() -> None:
    """Connection errors become the expected domain error."""
    with pytest.raises(idle_release.ComfyUnavailable):
        idle_release.HttpComfy("http://127.0.0.1:1", timeout_s=1).snapshot()


def test_stack_keeps_automatic_release_disabled() -> None:
    """Keep models resident across stack deployments and preserve generation flags."""
    service = STACK["services"]["comfy-idle-release"]
    assert service["deploy"]["replicas"] == 0
    env = dict(item.split("=", 1) for item in service["environment"])
    assert env["COMFY_IDLE_RELEASE_S"] == "${COMFY_IDLE_RELEASE_S:-600}"
    assert "node.labels.node.ephemeral != true" in service["deploy"]["placement"]["constraints"]
    # docker stack deploy ignores the short tmpfs key, which would leave /tmp read-only
    assert "tmpfs" not in service
    mount = next(v for v in service["volumes"] if v["type"] == "tmpfs")
    assert env["COMFY_IDLE_HEARTBEAT"].startswith(mount["target"] + "/")
    assert service["configs"][0]["target"] == service["command"][-1]
    assert service["networks"] == ["traefik"]
    assert "traefik" in STACK["services"]["comfy-gpu"]["networks"]
    command = STACK["services"]["comfy-gpu"]["command"]
    assert command[-5:] == ["--gpu-only", "--fast", "fp16_accumulation", "fp8_matrix_mult", "cublas_ops"]


def test_whisper_restarts_after_a_clean_exit() -> None:
    """A task that exits 0 during a node loss must be replaced."""
    stack = yaml.safe_load((ROOT / "stacks/llms/speech-gpu.yml").read_text(encoding="utf-8"))
    assert stack["services"]["whisper"]["deploy"]["restart_policy"]["condition"] == "any"
