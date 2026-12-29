#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["typer>=0.20,<1", "rich>=14,<15", "pydantic-settings>=2.11,<3"]
# ///
"""Counts the system calls of a first and a second scan of a generated tree, and the size of the index.

The numbers come from `strace -c`, not from the program's own counters. The size of an index with one row per file is
measured on the same tree, because that is the alternative docs/adr/disk_index_adr.md rejects.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import tempfile
import time
from pathlib import Path

import typer
from pydantic_settings import BaseSettings, SettingsConfigDict
from rich.console import Console

STAT = {"statx", "newfstatat", "fstat", "lstat", "stat"}
LIST = {"getdents64"}
OPEN = {"openat2", "openat", "open"}
ROW = re.compile(r"^\s*[\d.]+\s+[\d.]+\s+\d+\s+(\d+)(?:\s+\d+)?\s+(\w+)\s*$")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="DISK_INDEX_BENCH_")

    directories: int = 20_000
    files_per_directory: int = 9
    # A second scan of an unchanged tree may use at most this share of the calls of the first one.
    max_second_share: float = 0.15


def generate(root: Path, settings: Settings) -> int:
    """A tree eight directories wide at every level, with names as long as those of build caches."""
    folders = [root]
    root.mkdir()
    for number in range(1, settings.directories):
        folder = folders[(number - 1) // 8] / f"directory-{number:07d}"
        folder.mkdir()
        folders.append(folder)
    for folder in folders:
        for number in range(settings.files_per_directory):
            with open(folder / f"object-{number:04d}-of-this-directory.bin", "wb") as file:
                file.write(b"x" * (number * 700))
    return len(folders) * (settings.files_per_directory + 1)


def traced(command: list[str], report: Path) -> dict[str, int]:
    result = subprocess.run(["strace", "-f", "-c", "-o", str(report), *command], capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"{command} ended with {result.returncode}: {result.stdout}{result.stderr}")
    calls = {match[2]: int(match[1]) for line in report.read_text().splitlines() if (match := ROW.match(line))}
    calls.pop("total", None)
    return {
        "stat": sum(calls.get(name, 0) for name in STAT),
        "readdir": sum(calls.get(name, 0) for name in LIST),
        "open": sum(calls.get(name, 0) for name in OPEN),
    }


def file_rows(root: Path, target: Path) -> int:
    """Size of a table with one row per file and the same facts a directory row has."""
    database = sqlite3.connect(target)
    database.execute(
        "CREATE TABLE file (directory_id INTEGER, name BLOB, ino INTEGER, nlink INTEGER, uid INTEGER, allocated INTEGER,"
        " size INTEGER, mtime_ns INTEGER, ctime_ns INTEGER, atime INTEGER, PRIMARY KEY (directory_id, name)) WITHOUT ROWID"
    )
    for number, (folder, _, names) in enumerate(os.walk(root)):
        for name in names:
            stat = os.lstat(os.path.join(folder, name))
            row = (number, os.fsencode(name), stat.st_ino, stat.st_nlink, stat.st_uid, stat.st_blocks * 512,
                   stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns, int(stat.st_atime))  # fmt: skip
            database.execute("INSERT INTO file VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", row)
    database.commit()
    database.execute("VACUUM")
    database.close()
    return target.stat().st_size


def main(program: Path) -> None:
    settings = Settings()
    console = Console(stderr=True)
    with tempfile.TemporaryDirectory(prefix="disk-index-bench-") as space:
        base = Path(space)
        root, index = base / "tree", base / "index.sqlite"
        console.print("generating the tree")
        inodes = generate(root, settings)
        time.sleep(3)  # a directory younger than two seconds would be listed again
        scan = [str(program.resolve()), "--db", str(index), "--json", "scan", "--root", str(root), "--max-iops", "0"]
        runs = {}
        for name, options in {
            "first": [],
            "second": ["--reverify-percent", "0"],
            "second_with_default_reverification": [],
        }.items():
            console.print(f"scan: {name}")
            started = time.monotonic()
            runs[name] = traced([*scan, *options], base / "strace.txt")
            runs[name]["seconds_under_strace"] = round(time.monotonic() - started, 1)
        size = index.stat().st_size
        rows = file_rows(root, base / "files.sqlite")
        million = 1_000_000 / inodes
        result = {
            "inodes": inodes,
            "directories": settings.directories,
            "runs": runs,
            "index_bytes": size,
            "index_bytes_per_directory": round(size / settings.directories),
            "index_mib_per_million_inodes": round(size * million / 2**20, 1),
            "with_file_rows_mib_per_million_inodes": round((size + rows) * million / 2**20, 1),
        }
        print(json.dumps(result, indent=2))
    first = sum(runs["first"][kind] for kind in ("stat", "readdir", "open"))
    second = sum(runs["second"][kind] for kind in ("stat", "readdir", "open"))
    if second > first * settings.max_second_share:
        console.print(f"a second scan made {second} calls, the first {first}")
        raise typer.Exit(1)


if __name__ == "__main__":
    typer.run(main)
