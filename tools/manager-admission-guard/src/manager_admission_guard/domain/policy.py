"""Pure admission rules for ad-hoc containers on the Swarm manager.

Rationale and thresholds: docs/adr/manager_admission_guard_adr.md.
"""

import re
from dataclasses import dataclass, replace
from enum import StrEnum

SWARM_TASK_LABEL = "com.docker.swarm.task.id"
EXEMPT_LABEL = "io.tralmor.manager-admission"
NANO_PER_CPU = 1_000_000_000
DEFAULT_CPU_PERIOD_US = 100_000


@dataclass(frozen=True)
class HostSignals:
    cpu_some_avg60: float
    memory_some_avg60: float
    swap_free_bytes: int


@dataclass(frozen=True)
class RunningContainer:
    """A running container as listed by the Engine: enough to count it against the budget."""

    id: str
    name: str
    labels: dict[str, str]


@dataclass(frozen=True)
class StartedContainer:
    """A container as inspected; 0 in a limit field means the Engine default (unlimited)."""

    id: str
    name: str
    image: str
    labels: dict[str, str]
    memory_bytes: int
    nano_cpus: int
    cpu_shares: int = 0
    cpu_quota: int = 0
    cpu_period: int = 0


@dataclass(frozen=True)
class Caps:
    """Limits to apply. nano_cpus == 0 means "leave the job's CPU quota as it is"."""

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


def is_adhoc(labels: dict[str, str]) -> bool:
    return SWARM_TASK_LABEL not in labels


def is_exempt(policy: Policy, name: str, labels: dict[str, str]) -> bool:
    return labels.get(EXEMPT_LABEL) == "exempt" or any(p.search(name) for p in policy.exempt_name_patterns)


def counted(policy: Policy, running: list[RunningContainer]) -> int:
    """Ad-hoc containers that spend the budget; exempt ones (label or long-lived builder name) do not."""
    return sum(is_adhoc(item.labels) and not is_exempt(policy, item.name, item.labels) for item in running)


def tighter_caps(container: StartedContainer, caps: Caps) -> Caps:
    """Never loosen a limit the job already set for itself (memory, CPU shares, CPU quota or NanoCpus)."""
    memory = caps.memory_bytes if container.memory_bytes == 0 else min(container.memory_bytes, caps.memory_bytes)
    shares = caps.cpu_shares if container.cpu_shares == 0 else min(container.cpu_shares, caps.cpu_shares)
    nano = caps.nano_cpus
    if container.nano_cpus:
        nano = 0  # the Engine rejects a quota update on a container created with NanoCpus
    elif container.cpu_quota > 0:
        period = container.cpu_period or DEFAULT_CPU_PERIOD_US  # 0 means the kernel default of 100 ms
        job_nano = container.cpu_quota * NANO_PER_CPU // period
        if job_nano <= caps.nano_cpus:
            nano = 0
    return Caps(cpu_shares=shares, nano_cpus=nano, memory_bytes=memory)


def decide(policy: Policy, signals: HostSignals, container: StartedContainer, running_adhoc: int) -> Decision:
    """Decide for one container that just started; running_adhoc is the counted total including it."""
    if not is_adhoc(container.labels):
        return Decision(Verdict.IGNORE, "swarm task")
    if is_exempt(policy, container.name, container.labels):
        return Decision(Verdict.EXEMPT, "exempt label or name")
    for pattern in policy.test_job_patterns:
        if pattern.search(container.name):
            return Decision(
                Verdict.REFUSE,
                f"test or build job name matches {pattern.pattern!r}; run tests and builds on frost-fang",
            )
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


def as_running_job(decision: Decision, container: StartedContainer, policy: Policy) -> Decision:
    """At start-up the guard only caps containers that were already running; it does not stop them."""
    if decision.verdict is not Verdict.REFUSE:
        return decision
    return replace(
        decision,
        verdict=Verdict.ADMIT,
        reason=f"already running when the guard started; capped instead of refused ({decision.reason})",
        caps=tighter_caps(container, policy.caps),
    )
