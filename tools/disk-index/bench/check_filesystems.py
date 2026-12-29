#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["typer>=0.20,<1"]
# ///
"""Scans real ext4 and btrfs filesystems in loop devices: a disk that is not mounted, another disk, a subvolume.

Needs `sudo` without a password for mounting; the scanner itself runs as the ordinary user.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from pathlib import Path

import typer


def root(*command: object) -> None:
    subprocess.run(["sudo", *map(str, command)], check=True, stdout=subprocess.DEVNULL)


def expect(actual: object, wanted: object, what: str) -> None:
    if actual != wanted:
        raise RuntimeError(f"{what}: {actual!r} instead of {wanted!r}")
    print("ok:", what)


class Scanner:
    def __init__(self, program: Path, index: Path) -> None:
        self._command = [str(program.resolve()), "--json", "--db", str(index)]

    def run(self, *arguments: object) -> tuple[int, dict]:
        result = subprocess.run([*self._command, *map(str, arguments)], capture_output=True, text=True)
        return result.returncode, json.loads(result.stdout)


def image(space: Path, name: str, kind: str) -> Path:
    path = space / f"{name}.img"
    with open(path, "wb") as file:
        file.truncate(256 * 2**20)
    root(f"mkfs.{kind}", "-q", path)
    return path


def mount(path: Path, place: Path) -> None:
    root("mount", "-o", "loop", path, place)
    root("chown", f"{os.getuid()}:{os.getgid()}", place)


def fill(folder: Path, files: int) -> None:
    folder.mkdir(parents=True)
    for number in range(files):
        (folder / f"file-{number}").write_bytes(b"x" * 9000)


def missing_disk(scanner: Scanner, space: Path) -> None:
    place = space / "disk"
    place.mkdir()
    first, second = image(space, "first", "ext4"), image(space, "second", "ext4")
    mount(first, place)
    try:
        root("rmdir", place / "lost+found")
        fill(place / "data", 7)
        code, answer = scanner.run("scan", "--root", place)
        expect((code, answer["tree"]["sums"]["files"]), (0, 7), "a mounted disk is indexed")
    finally:
        root("umount", place)

    code, answer = scanner.run("scan", "--root", place)
    expect((code, answer["code"]), (1, "filesystem_changed"), "a scan without the disk fails")
    code, answer = scanner.run("query", "--path", place)
    tree = answer["trees"][0]
    expect((code, tree["sums"]["files"]), (11, 7), "the index keeps its rows and calls them stale")
    expect(tree["staleness"]["kind"], "root_unavailable", "the answer says why")

    mount(second, place)
    try:
        root("rmdir", place / "lost+found")
        fill(place / "other", 2)
        expect(scanner.run("scan", "--root", place)[0], 1, "another disk in the same place is refused")
        code, answer = scanner.run("scan", "--root", place, "--accept-new-filesystem")
        expect((code, answer["tree"]["sums"]["files"]), (0, 2), "it replaces the old one when the caller says so")
    finally:
        root("umount", place)


def subvolume(scanner: Scanner, space: Path) -> None:
    place = space / "btrfs"
    place.mkdir()
    mount(image(space, "third", "btrfs"), place)
    try:
        fill(place / "plain", 3)
        fill(place / "holder" / "own", 1)
        inside = place / "holder" / "subvolume"
        root("btrfs", "subvolume", "create", inside)
        root("chown", f"{os.getuid()}:{os.getgid()}", inside)
        fill(inside / "data", 5)
        for what in ("the first scan", "the second scan"):
            code, answer = scanner.run("scan", "--root", place)
            names = [path["text"] for path in answer["skipped_filesystems"]]
            expect((code, names), (10, [str(inside)]), f"{what} is partial and names the subvolume")
        code, answer = scanner.run("query", "--path", place / "holder")
        expect((code, answer["trees"][0]["sums"]["reclaimable_bytes"]), (10, None), "its folder is partial too")
        expect(scanner.run("query", "--path", place / "plain")[0], 0, "a folder beside it is complete")
        code, answer = scanner.run("scan", "--root", inside)
        expect((code, answer["tree"]["sums"]["files"]), (0, 5), "the subvolume can be a root of its own")
    finally:
        root("umount", place)


def main(program: Path) -> None:
    with tempfile.TemporaryDirectory(prefix="disk-index-fs-") as name:
        space = Path(name)
        scanner = Scanner(program, space / "index.sqlite")
        missing_disk(scanner, space)
        subvolume(scanner, space)


if __name__ == "__main__":
    typer.run(main)
