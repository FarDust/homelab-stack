"""Decisions that need no cluster: placement, the variables file and whether a stop can be trusted."""

import re

from opengym_ops.domain.errors import OpsError
from opengym_ops.domain.models import Node, Snapshot, Task

ENDED = {"complete", "failed", "shutdown", "rejected", "orphaned", "remove"}


def the_node_of(nodes: list[Node], tier: str) -> Node:
    """The volume is local, so a label that fits two nodes would let Swarm start on an empty volume."""
    fits = [n for n in nodes if n.labels.get("load.tier") == tier and n.labels.get("node.ephemeral") != "true"]
    if len(fits) != 1:
        names = ", ".join(n.name for n in fits) or "none"
        raise OpsError(f"load.tier == {tier} must fit exactly one permanent node; it fits: {names}")
    return fits[0]


def usable_target(nodes: list[Node], tier: str) -> Node:
    node = the_node_of(nodes, tier)
    if not node.usable:
        raise OpsError(f"{node.name} is not ready and active, so nothing can move to it")
    return node


def writers(tasks: list[Task]) -> set[str]:
    """Tasks that Swarm wants; the history can also hold the last one of a node that was lost, "running" for ever."""
    return {task.id for task in tasks if task.wanted and task.state not in ENDED}


def has_ended(tasks: list[Task], stopping: set[str]) -> bool:
    """Swarm deletes the stopped tasks of a service that is scaled to zero, so a missing one has ended."""
    return all(task.state in ENDED for task in tasks if task.id in stopping)


def final_since(snapshot: Snapshot | None, epoch: int, since: int) -> Snapshot:
    """The keeper makes this copy only after openGym has exited, and marks it final only when it is good."""
    if snapshot is None or snapshot.epoch != epoch or snapshot.unix < since:
        raise OpsError("openGym stopped without a good last copy in the store; read its log")
    return snapshot


def require_digest(image: str) -> None:
    """A tag can point to another image tomorrow, and then a restart on a new node would run other code."""
    if not re.search(r"@sha256:[0-9a-f]{64}$", image):
        raise OpsError(f"the image {image} has no digest; set OPENGYM_API_IMAGE to name:tag@sha256:...")


def read_variable(text: str, name: str) -> str:
    """A plain value, also when a comment follows it as in .env.example."""
    found = re.findall(rf"^(?:export[ \t]+)?{name}=[\"']?([A-Za-z0-9._-]+)[\"']?[ \t]*(?:[ \t]#.*)?$", text, re.M)
    if len(found) != 1:
        raise OpsError(f"{name} must be assigned a plain value exactly once in the variables file")
    return found[0]


def set_variables(text: str, values: dict[str, str]) -> str:
    """Replaces literal assignments in a shell variables file and leaves every other byte alone, comments included."""
    for name, value in values.items():
        if not re.fullmatch(r"[A-Za-z0-9._-]+", value):
            raise OpsError(f"{name}: refusing to write {value!r} into a shell file")
        pattern = re.compile(rf"^((?:export[ \t]+)?{name}=).*?([ \t]+#.*)?$", re.M)
        if len(pattern.findall(text)) != 1:
            raise OpsError(f"{name} must be assigned exactly once in the variables file")
        text = pattern.sub(lambda m, v=value: m[1] + v + (m[2] or ""), text)
    return text
