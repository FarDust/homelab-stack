"""Exercise the real staged-content hook, including mixed safe and unsafe paths."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

HOME = "/" + "home" + "/"
ROOT = "/" + "root" + "/"


@pytest.mark.parametrize(
    "path,content,accepted",
    [
        ("tools/node-retention/deploy/example@.service", f"ExecStart={HOME}%i/tool\n", True),
        ("tools/node-retention/deploy/example@.service", f"ExecStart={HOME}alice/tool\n", False),
        ("tools/node-retention/deploy/example@.service", f"ExecStart={HOME}%i/tool {HOME}alice/key\n", False),
        ("tools/node-retention/deploy/example@.service", f"ExecStart={HOME}%i/tool {ROOT}key\n", False),
        ("tools/node-retention/deploy/example@.service", f"ExecStart={HOME}%invalid/tool\n", False),
        ("tools/node-retention/deploy/example.service", f"ExecStart={HOME}%i/tool\n", False),
        ("elsewhere/example@.service", f"ExecStart={HOME}%i/tool\n", False),
        ("tools/node-retention/tests/test_local_path_hook.py", Path(__file__).read_text(encoding="utf-8"), True),
        (
            "docs/adr/node_disk_retention_adr.md",
            (Path(__file__).resolve().parents[3] / "docs/adr/node_disk_retention_adr.md").read_text(encoding="utf-8"),
            True,
        ),
    ],
)
def test_staged_systemd_instance_home(
    tmp_path: Path, path: str, content: str, accepted: bool
) -> None:
    bash = shutil.which("bash")
    git = shutil.which("git")
    assert bash is not None, "Bash is required to verify the installed hook"
    assert git is not None, "Git is required to verify staged-content behavior"
    root = Path(__file__).resolve().parents[3]
    hook = root / "scripts" / "check-no-local-paths.sh"
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    subprocess.run([git, "init", "-q", str(tmp_path)], check=True, env=env)
    target = tmp_path / path
    target.parent.mkdir(parents=True)
    target.write_text(content, encoding="utf-8", newline="\n")
    subprocess.run([git, "-C", str(tmp_path), "add", "--", path], check=True, env=env)
    result = subprocess.run(
        [bash, "-s"], input=hook.read_bytes(),
        cwd=tmp_path, env=env, capture_output=True, timeout=15,
    )
    assert result.returncode == (0 if accepted else 1), result.stdout + result.stderr
    assert (b"contains blocked host path pattern" in result.stdout) is not accepted
