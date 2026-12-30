"""A small fake of the `docker` command: the behaviour that matters for ownership, in memory."""

import re
import subprocess
from collections.abc import Callable

KINDS = ("container", "network", "volume")
WITH_VALUE = {
    "--label", "--name", "--network", "--network-alias", "--memory", "--memory-swap", "--cpus", "--entrypoint",
    "--user", "--tmpfs", "--hostname", "-w", "--cap-drop", "--security-opt", "--stop-timeout", "-e", "-v",
}  # fmt: skip


class FakeDocker:
    """The parts of Docker's behaviour that matter for ownership, in memory."""

    def __init__(self) -> None:
        self.items: dict[str, dict[str, dict]] = {kind: {} for kind in KINDS}
        self.calls: list[list[str]] = []
        self.count = 0
        self.changes = 0
        self.interrupt: tuple[int, str] | None = None  # number of the change, and "before" or "after" it
        self.stuck: set[str] = set()  # names Docker refuses to remove
        self.broken: str | None = None  # a command that fails
        self.on_exec: Callable[[list[str]], str] = lambda args: "ok"

    def add(self, kind: str, name: str, labels: dict[str, str] | None = None, anonymous: tuple[str, ...] = ()) -> str:
        self.count += 1
        item = name if kind == "volume" else f"{self.count:012x}"
        self.items[kind][name] = {"id": item, "labels": labels or {}, "anonymous": anonymous}
        return item

    def names(self, kind: str) -> set[str]:
        return set(self.items[kind])

    def __call__(self, command: list[str], **_: object) -> subprocess.CompletedProcess:
        args = command[1:]
        self.calls.append(args)
        reading = args[0] in ("ps", "logs", "inspect", "wait") or args[1] in ("ls", "inspect")
        if reading:
            return self._answer(command, args)
        self.changes += 1
        if self.interrupt == (self.changes, "before"):
            raise KeyboardInterrupt
        done = self._answer(command, args)
        if self.interrupt == (self.changes, "after"):
            raise KeyboardInterrupt
        return done

    def _answer(self, command: list[str], args: list[str]) -> subprocess.CompletedProcess:
        try:
            if self.broken and " ".join(args).startswith(self.broken):
                raise LookupError("the daemon does not answer")
            return subprocess.CompletedProcess(command, 0, self._do(args), "")
        except LookupError as exc:
            return subprocess.CompletedProcess(command, 1, "", str(exc))

    def _do(self, args: list[str]) -> str:
        match args:
            case ["ps", *rest]:
                return self._list("container", rest)
            case [("network" | "volume") as kind, "ls", *rest]:
                return self._list(kind, rest)
            case ["network", "disconnect", network, _container]:
                self._find("network", network)
                return ""
            case ["network", "create", *rest]:
                if rest[-1] in self.items["network"]:
                    raise LookupError("network already exists")
                return self.add("network", rest[-1], self._labels(rest))
            case ["volume", "create", *rest]:
                # Docker returns an existing volume and keeps its labels.
                if rest[-1] not in self.items["volume"]:
                    self.add("volume", rest[-1], self._labels(rest))
                return rest[-1]
            case ["volume", "inspect", "-f", template, name]:
                key = re.fullmatch(r'\{\{index \.Labels "(.+)"\}\}', template)[1]
                return self.items["volume"][name]["labels"].get(key, "")
            case [("run" | "create") as verb, *rest]:
                return self._create(verb, rest)
            case ["rm", *rest]:
                return self._remove("container", rest)
            case [("network" | "volume") as kind, "rm", *rest]:
                return self._remove(kind, rest)
            case ["exec", *rest]:
                return self.on_exec(rest)
            case ["cp", *_]:
                return ""
            case ["start", name]:
                return self.items["container"][name]["id"]
            case ["logs", name]:
                return f"log of {self._find('container', name)}"
        raise AssertionError(f"the fake does not know: docker {' '.join(args)}")

    @staticmethod
    def _labels(args: list[str]) -> dict[str, str]:
        pairs = [args[n + 1] for n, arg in enumerate(args) if arg == "--label"]
        return dict(pair.split("=", 1) for pair in pairs)

    def _list(self, kind: str, args: list[str]) -> str:
        chosen = dict(self.items[kind])
        for n, arg in enumerate(args):
            if arg != "--filter":
                continue
            key, value = args[n + 1].split("=", 1)
            if key == "label":
                name, wanted = value.split("=", 1)
                chosen = {k: v for k, v in chosen.items() if v["labels"].get(name) == wanted}
            elif key == "name":
                chosen = {k: v for k, v in chosen.items() if re.search(value, k)}
            else:
                raise AssertionError(f"unknown filter {key}")
        if "--format" not in args:
            return "\n".join(item["id"] for item in chosen.values())
        key = re.fullmatch(r'\{\{\.Names?\}\}\|\{\{\.Label "(.+)"\}\}', args[args.index("--format") + 1])[1]
        return "\n".join(f"{name}|{item['labels'].get(key, '')}" for name, item in chosen.items())

    def _create(self, verb: str, args: list[str]) -> str:
        options: dict[str, list[str]] = {}
        n = 0
        while args[n].startswith("-"):
            if args[n] in WITH_VALUE:
                options.setdefault(args[n], []).append(args[n + 1])
                n += 1
            n += 1
        name = options.get("--name", [f"random-{self.count}"])[0]
        if name in self.items["container"]:
            raise LookupError(f"the container name {name} is already in use")
        for mount in options.get("-v", []):
            volume = mount.split(":")[0]
            if volume not in self.items["volume"]:
                self.add("volume", volume)  # created by `-v`, without a label
        if "--rm" in args[:n]:
            return "output"
        unnamed = f"unnamed-{self.count}"
        self.add("volume", unnamed)
        return self.add("container", name, self._labels(args[:n]), (unnamed,))

    def _find(self, kind: str, wanted: str) -> str:
        for name, item in self.items[kind].items():
            if wanted in (name, item["id"]):
                return name
        raise LookupError(f"no such {kind}: {wanted}")

    def _remove(self, kind: str, args: list[str]) -> str:
        for wanted in [arg for arg in args if not arg.startswith("-")]:
            name = self._find(kind, wanted)
            if name in self.stuck:
                raise LookupError(f"{name} is in use")
            item = self.items[kind].pop(name)
            if "-v" in args:
                for volume in item["anonymous"]:
                    self.items["volume"].pop(volume)
        return ""
