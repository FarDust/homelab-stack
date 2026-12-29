#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["jsonschema>=4.25,<5", "typer>=0.20,<1"]
# ///
"""Validates one real answer of every kind against the committed JSON Schema, with an independent validator."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from pathlib import Path

import jsonschema
import typer

SCHEMA = Path(__file__).parents[1] / "schema" / "disk-index.v1.schema.json"
SIZES = {"observed_at": 1, "sizes": [{"object": "image", "id": "sha256:aa", "size_bytes": 2}]}


def main(program: Path) -> None:
    schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
    validator_class = jsonschema.validators.validator_for(schema)
    validator_class.check_schema(schema)
    validator = validator_class(schema)
    put = validator_class({"$ref": "#/$defs/DockerSizesInput", "$defs": schema["$defs"]})
    put.validate(SIZES)
    with tempfile.TemporaryDirectory() as space:
        root = os.fsencode(space) + b"/tree"
        os.makedirs(root + b"/caf\xe9/below")
        database = f"{space}/index.sqlite"
        for expected, arguments, text in (
            (1, ["query"], None),
            (10, ["scan", "--root", root, "--max-calls", "1"], None),
            (0, ["scan", "--root", root], None),
            (0, ["refresh", "--path", root], None),
            (0, ["query", "--path", root, "--depth", "9", "--large-files", "5"], None),
            (11, ["query", "--max-age", "-1"], None),
            (0, ["export"], None),
            (0, ["docker-sizes", "put"], json.dumps(SIZES).encode()),
        ):
            command = [program.resolve(), "--json", "--db", database, *arguments]
            result = subprocess.run(command, input=text, capture_output=True)
            if result.returncode != expected:
                raise RuntimeError(f"{arguments} ended with {result.returncode}: {result.stdout!r}{result.stderr!r}")
            validator.validate(json.loads(result.stdout))
            print("valid:", arguments[0], expected)


if __name__ == "__main__":
    typer.run(main)
