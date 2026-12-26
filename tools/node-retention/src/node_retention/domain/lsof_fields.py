"""Recognize complete positive records in lsof -Fpcfn output, independently of its exit status."""

from dataclasses import dataclass


@dataclass(frozen=True)
class LsofReference:
    pid: int
    descriptor: str
    name: str


def positive_records(text: str) -> tuple[LsofReference, ...]:
    pid: int | None = None
    descriptor: str | None = None
    found: list[LsofReference] = []
    for line in text.splitlines(keepends=True):
        if not line.endswith("\n"):
            break  # A timeout can leave the final field only partially captured.
        field = line[:-1]
        if field.startswith("p"):
            value = field[1:]
            pid = int(value) if len(value) <= 20 and value.isascii() and value.isdecimal() and int(value) > 0 else None
            descriptor = None
        elif field.startswith("f"):
            value = field[1:]
            descriptor = value if ((value.isascii() and value.isdecimal())
                                    or value in {"cwd", "rtd", "txt", "mem", "DEL", "ltx"}) else None
        elif field.startswith("n"):
            name = field[1:]
            if pid is not None and descriptor is not None and name.startswith("/") and "\x00" not in name:
                found.append(LsofReference(pid=pid, descriptor=descriptor, name=name))
            descriptor = None
        elif not field.startswith("c"):
            descriptor = None
    return tuple(found)
