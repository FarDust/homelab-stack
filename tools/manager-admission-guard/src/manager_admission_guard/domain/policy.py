"""Pure admission rules for ad-hoc containers on the Swarm manager.

Rationale and thresholds: docs/adr/manager_admission_guard_adr.md.
"""

import re
from dataclasses import dataclass
from enum import StrEnum

SWARM_TASK_LABEL = "com.docker.swarm.task.id"
EXEMPT_LABEL = "io.tralmor.manager-admission"


@dataclass(frozen=True)
class HostSignals:
    cpu_some_avg60: float
    memory_some_avg60: float
    swap_free_bytes: int


@dataclass(frozen=True)
class StartedContainer:
    id: str
    name: str
    image: str
    labels: dict[str, str]
    memory_bytes: int
    nano_cpus: int


@dataclass(frozen=True)
class Caps:
    cpu_shares: int
    nano_cpus: int
    memory_bytes: int


@dataclass(frozen=True)
class Policy:
    max_adhoc: int
    cpu_refuse_pct: float
    memory_refuse_pct: float
    min_swap_free_bytes: int
    test_job_patterns: tuple[re.Pattern[str], ...]
    caps: Caps
    exempt_name_patterns: tuple[re.Pattern[str], ...] = ()


class Verdict(StrEnum):
    IGNORE = "ignore"
    EXEMPT = "exempt"
    ADMIT = "admit"
    REFUSE = "refuse"


@dataclass(frozen=True)
class Decision:
    verdict: Verdict
    reason: str
    caps: Caps | None = None


def is_adhoc(container: StartedContainer) -> bool:
    return SWARM_TASK_LABEL not in container.labels


def tighter_caps(container: StartedContainer, caps: Caps) -> Caps:
    """Never loosen a limit the job already set for itself.

    Docker reports 0 for "unlimited". A job that set its own NanoCpus keeps it (nano_cpus=0 means "leave"),
    because the Engine rejects a CPU quota update on a container created with NanoCpus.
    """
    memory = caps.memory_bytes if container.memory_bytes == 0 else min(container.memory_bytes, caps.memory_bytes)
    nano = caps.nano_cpus if container.nano_cpus == 0 else 0
    return Caps(cpu_shares=caps.cpu_shares, nano_cpus=nano, memory_bytes=memory)


def is_exempt_name(policy: Policy, name: str) -> bool:
    return any(pattern.search(name) for pattern in policy.exempt_name_patterns)


def counted(policy: Policy, running_adhoc_names: list[str]) -> int:
    """Ad-hoc containers that spend the budget; long-lived exempt helpers (the buildx builder) do not."""
    return sum(not is_exempt_name(policy, name) for name in running_adhoc_names)


def decide(policy: Policy, signals: HostSignals, container: StartedContainer, running_adhoc: int) -> Decision:
    """Decide for one container that just started; running_adhoc is the counted total including it."""
    if not is_adhoc(container):
        return Decision(Verdict.IGNORE, "swarm task")
    if container.labels.get(EXEMPT_LABEL) == "exempt":
        return Decision(Verdict.EXEMPT, f"label {EXEMPT_LABEL}=exempt")
    if is_exempt_name(policy, container.name):
        return Decision(Verdict.EXEMPT, "exempt name")
    for pattern in policy.test_job_patterns:
        if pattern.search(container.name):
            return Decision(Verdict.REFUSE, f"test job name matches {pattern.pattern!r}; run tests on frost-fang")
    if running_adhoc > policy.max_adhoc:
        return Decision(Verdict.REFUSE, f"{running_adhoc} ad-hoc containers running, budget {policy.max_adhoc}")
    if signals.memory_some_avg60 >= policy.memory_refuse_pct:
        return Decision(
            Verdict.REFUSE, f"memory PSI some avg60 {signals.memory_some_avg60:.1f} >= {policy.memory_refuse_pct}"
        )
    if signals.swap_free_bytes < policy.min_swap_free_bytes:
        return Decision(
            Verdict.REFUSE,
            f"swap free {signals.swap_free_bytes >> 20} MiB < {policy.min_swap_free_bytes >> 20} MiB",
        )
    if signals.cpu_some_avg60 >= policy.cpu_refuse_pct:
        return Decision(Verdict.REFUSE, f"CPU PSI some avg60 {signals.cpu_some_avg60:.1f} >= {policy.cpu_refuse_pct}")
    return Decision(Verdict.ADMIT, "within budget", tighter_caps(container, policy.caps))
