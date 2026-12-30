"""Only a branch of a real Git server is a copy elsewhere (docs/adr/node_disk_retention_adr.md, "Real Git servers")."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from node_retention.adapters.git_custody import GitCustody
from node_retention.adapters.git_servers import is_real_server

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
SERVER = "https://github.com/example/repo.git"


def _git(cwd: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false", *args],
        cwd=cwd, check=True, capture_output=True, text=True,
        env=env | {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"},
    ).stdout  # fmt: skip


def _source(tmp_path: Path, name: str = "source") -> Path:
    repo = tmp_path / name
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "a.txt").write_text("a\n", newline="\n")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-q", "-m", "a")
    return repo


def _server_clone(tmp_path: Path) -> Path:
    """A clone as Git leaves it after a fetch from a server: the branch and the server's address."""
    source, tree = _source(tmp_path), tmp_path / "job"
    tree.mkdir()
    _git(tree, "clone", "-q", str(source), "src")
    _git(tree / "src", "remote", "set-url", "origin", SERVER)
    return tree


def _reason(path: Path, **kwargs) -> str | None:
    return GitCustody(**kwargs).unpreserved_work(str(path))


def test_a_clone_of_a_server_is_saved(tmp_path: Path) -> None:
    assert _reason(_server_clone(tmp_path)) is None


def test_two_clones_of_each_other_are_both_kept(tmp_path: Path) -> None:
    first = _source(tmp_path, "first")
    _git(tmp_path, "clone", "-q", str(first), "second")
    _git(first, "remote", "add", "second", str(tmp_path / "second"))
    _git(first, "fetch", "-q", "second")
    for clone in (first, tmp_path / "second"):
        assert "of a real Git server" in str(_reason(clone))


def test_a_clone_of_a_bundle_in_its_own_tree_is_kept(tmp_path: Path) -> None:
    source, tree = _source(tmp_path), tmp_path / "job"
    tree.mkdir()
    _git(source, "bundle", "create", "-q", str(tree / "b.bundle"), "--all")
    _git(tree, "clone", "-q", "-b", "main", "b.bundle", "src")
    assert "of a real Git server" in str(_reason(tree))


@pytest.mark.parametrize("gone", ["folder", "remote"])
def test_a_clone_whose_origin_is_gone_is_kept(tmp_path: Path, gone: str) -> None:
    source = _source(tmp_path)
    _git(tmp_path, "clone", "-q", str(source), "clone")
    if gone == "folder":
        source.rename(tmp_path / "elsewhere")
    else:
        head = _git(tmp_path / "clone", "rev-parse", "HEAD").strip()
        _git(tmp_path / "clone", "remote", "remove", "origin")
        _git(tmp_path / "clone", "update-ref", "refs/remotes/origin/main", head)
    assert "of a real Git server" in str(_reason(tmp_path / "clone"))


def test_a_commit_only_a_local_remote_has_is_kept_beside_a_server(tmp_path: Path) -> None:
    tree = _server_clone(tmp_path)
    other = tmp_path / "source"
    (other / "a.txt").write_text("b\n", newline="\n")
    _git(other, "commit", "-q", "-am", "only in the other folder")
    _git(tree / "src", "remote", "add", "other", str(other))
    _git(tree / "src", "fetch", "-q", "other")
    assert "of a real Git server" in str(_reason(tree))


def test_a_remote_below_the_name_of_a_server_does_not_count_for_it(tmp_path: Path) -> None:
    tree = _server_clone(tmp_path)
    other = tmp_path / "source"
    (other / "a.txt").write_text("b\n", newline="\n")
    _git(other, "commit", "-q", "-am", "only in the other folder")
    config = tree / "src" / ".git" / "config"
    config.write_text(
        config.read_text() + f'[remote "origin/x"]\n\turl = {other.as_posix()}\n'
        "\tfetch = +refs/heads/*:refs/remotes/origin/x/*\n", newline="\n"
    )  # fmt: skip
    _git(tree / "src", "fetch", "-q", "origin/x")
    assert "of a real Git server" in str(_reason(tree))


@pytest.mark.parametrize("where", ["repository", "user"])
def test_an_address_rewritten_to_a_local_path_is_not_a_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    tree = _server_clone(tmp_path)
    key, value = f"url.{(tmp_path / 'mirror').as_posix()}/.insteadOf", "https://github.com/"
    if where == "repository":
        _git(tree / "src", "config", key, value)
    else:
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "home" / "xdg"))
        (tmp_path / "home").mkdir()
        (tmp_path / "home" / ".gitconfig").write_text(
            f'[url "{(tmp_path / "mirror").as_posix()}/"]\n\tinsteadOf = {value}\n', newline="\n"
        )
    assert "of a real Git server" in str(_reason(tree))


def test_a_short_address_rewritten_to_a_server_is_one(tmp_path: Path) -> None:
    tree = _server_clone(tmp_path)
    _git(tree / "src", "remote", "set-url", "origin", "gh:example/repo.git")
    _git(tree / "src", "config", "url.https://github.com/.insteadOf", "gh:")
    assert _reason(tree) is None


def test_a_push_address_on_this_machine_is_not_a_server(tmp_path: Path) -> None:
    # A push writes the remote-tracking branch too, so the branch may only ever have reached the local folder.
    tree = _server_clone(tmp_path)
    _git(tree / "src", "remote", "set-url", "--push", "origin", str(tmp_path / "mirror"))
    assert "of a real Git server" in str(_reason(tree))


def test_the_names_of_this_node_are_not_a_server(tmp_path: Path) -> None:
    tree = _server_clone(tmp_path)
    _git(tree / "src", "remote", "set-url", "origin", "ssh://git@node-a.example.org/repo.git")
    assert _reason(tree, own_hosts=frozenset({"node-b"})) is None
    assert "of a real Git server" in str(_reason(tree, own_hosts=frozenset({"node-a"})))


def test_a_submodule_repository_left_with_a_local_origin_is_kept(tmp_path: Path) -> None:
    tree = _server_clone(tmp_path)
    module = tree / "src" / ".git" / "modules" / "dep"
    module.parent.mkdir()
    _git(tmp_path, "clone", "-q", "--bare", str(tmp_path / "source"), str(module))
    head = _git(module, "rev-parse", "HEAD").strip()
    _git(module, "update-ref", "refs/remotes/origin/main", head)
    assert "submodule repository" in str(_reason(tree))
    _git(module, "remote", "set-url", "origin", SERVER)
    assert _reason(tree) is None


def _pull_request_checkout(tmp_path: Path, ref: str = "pull/7/merge") -> Path:
    """What `actions/checkout` leaves for a pull request: a detached HEAD and one ref below no remote's name."""
    source, src = _source(tmp_path), tmp_path / "job" / "src"
    src.mkdir(parents=True)
    _git(src, "init", "-q")
    _git(src, "remote", "add", "origin", SERVER)
    _git(src, "fetch", "-q", "--depth=1", str(source), f"+HEAD:refs/remotes/{ref}")
    _git(src, "checkout", "-q", "--force", f"refs/remotes/{ref}")
    return tmp_path / "job"


@pytest.mark.parametrize("ref", ["pull/7/merge", "pull/7/head"])
def test_a_pull_request_checkout_of_a_server_is_saved(tmp_path: Path, ref: str) -> None:
    assert _reason(_pull_request_checkout(tmp_path, ref)) is None


def test_a_commit_on_top_of_a_pull_request_checkout_is_kept(tmp_path: Path) -> None:
    tree = _pull_request_checkout(tmp_path)
    (tree / "src" / "a.txt").write_text("b\n", newline="\n")
    _git(tree / "src", "commit", "-q", "-am", "local")
    assert "of a real Git server" in str(_reason(tree))


@pytest.mark.parametrize(("name", "url"), [("other", "/srv/other"), ("pull", SERVER), ("pull/7", SERVER)])
def test_a_pull_request_ref_that_another_remote_may_have_written_is_kept(tmp_path: Path, name: str, url: str) -> None:
    tree = _pull_request_checkout(tmp_path)
    config = tree / "src" / ".git" / "config"
    config.write_text(config.read_text() + f'[remote "{name}"]\n\turl = {url}\n', newline="\n")
    if name == "other":
        assert "of a real Git server" in str(_reason(tree))
    else:  # it counts as a branch of that server, not as a pull request of `origin`
        assert _reason(tree) is None
        _git(tree / "src", "remote", "set-url", name, "/srv/other")
        assert "of a real Git server" in str(_reason(tree))


@pytest.mark.parametrize("ref", ["pull/x/merge", "pull/7/other", "pull/7/merge/x"])
def test_only_the_two_refs_of_a_numbered_pull_request_count(tmp_path: Path, ref: str) -> None:
    assert "of a real Git server" in str(_reason(_pull_request_checkout(tmp_path, ref)))


def test_a_pull_request_ref_without_any_remote_is_kept(tmp_path: Path) -> None:
    tree = _pull_request_checkout(tmp_path)
    _git(tree / "src", "config", "--remove-section", "remote.origin")
    assert "of a real Git server" in str(_reason(tree))


OWN = frozenset({"node-a", "100.64.0.7"})


@pytest.mark.parametrize(
    "url",
    [
        SERVER, "https://user@github.com/o/r", "ssh://git@github.com:22/o/r.git", "git@github.com:o/r.git", "github.com:o/r",
        "https://100.64.0.8/o/r", "git@[2001:db8::1]:o/r", "HTTPS://GitHub.com/o/r",
    ],
)  # fmt: skip
def test_real_servers(url: str) -> None:
    assert is_real_server(url, OWN)


@pytest.mark.parametrize(
    "url",
    [
        "", "origin", "/srv/repo.git", "../repo", "./a:b", "repo/a:b", "C:/repo", "C:\\repo", "file:///srv/repo", "file://github.com/x",
        "/tmp/b.bundle", "b.bundle", "http://github.com/o/r", "git://github.com/o/r", "ext::sh -c x", "fd::3", "https:///x",
        "https://localhost/r", "https://LOCALHOST.:443/r", "ssh://git@127.0.0.1/r", "https://127.1/r", "https://2130706433/r",
        "https://0.0.0.0/r", "https://[::1]:8443/r", "https://[::ffff:127.0.0.1]/r", "git@[::1]:r", "x.localhost:r", "git@localhost:r",
        "https://node-a/r", "git@NODE-A:r", "https://node-a.tail.example/r", "https://100.64.0.7/r", "ssh://-oProxyCommand=x/r",
        "https://host.docker.internal/r", "https://[bad/r",
    ],
)  # fmt: skip
def test_addresses_that_are_not_a_real_server(url: str) -> None:
    assert not is_real_server(url, OWN)
