#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""Runs the shared protection cases through the rules of node-retention, which PYTHONPATH must hold.

`tests/protection.rs` runs the same file through the rules of disk-index. This side also checks that every entry of the
Python lists has a case, so an entry that is added there makes disk-index fail until it has it too.
"""

from __future__ import annotations

import json
from fnmatch import fnmatch
from pathlib import Path

from node_retention.domain import protection

CASES = json.loads((Path(__file__).parents[2] / "shared" / "protection_cases.json").read_text(encoding="utf-8"))
RULES = {None: None, "model weights": "model_weights", "game world or save": "world_or_save"}


def directory(path: str) -> tuple[str | None, str | None]:
    root = protection.protected_root(path)
    if root is not None:
        return "protected_root", root
    folder = protection.model_folder(path)
    return (None, None) if folder is None else ("model_folder", folder)


def wrong_answers() -> list[str]:
    wrong = []
    for path, size, rule in CASES["files"]:
        found = RULES[protection.protected_file(path, size)]
        if found != rule:
            wrong.append(f"{path} with {size} bytes: {found}, the cases say {rule}")
    for path, rule, by in CASES["directories"]:
        found = directory(path)
        if found != (rule, by):
            wrong.append(f"{path}: {found}, the cases say {(rule, by)}")
    return wrong


def entries_without_a_case() -> list[str]:
    names = [path.lower().rsplit("/", 1)[1] for path, _, rule in CASES["files"] if rule is not None]
    folders = [by for _, rule, by in CASES["directories"] if rule == "model_folder"]
    in_packages = {part for path, _, rule in CASES["files"] if rule is None for part in path.split("/")}
    roots = {path for path, rule, _ in CASES["directories"] if rule == "protected_root"}
    globs = (*protection._WEIGHTS, *protection._WEIGHTS_WHEN_LARGE, *protection._WORLDS_AND_SAVES)
    return [
        *(root for root in protection.PROTECTED_ROOTS if root not in roots),
        *("/".join(parts) for parts in protection._MODEL_FOLDERS if not any(f.endswith("/" + "/".join(parts)) for f in folders)),
        *(glob for glob in globs if not any(fnmatch(name, glob) for name in names)),
        *(name for name in protection._PACKAGE_FOLDERS if name not in in_packages),
    ]


def main() -> None:
    problems = [*wrong_answers(), *(f"no case covers {entry}" for entry in entries_without_a_case())]
    if problems:
        raise SystemExit("\n".join(problems))
    print(f"node-retention agrees with {len(CASES['files'])} file and {len(CASES['directories'])} directory cases")


if __name__ == "__main__":
    main()
