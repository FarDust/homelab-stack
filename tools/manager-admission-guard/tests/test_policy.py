import re

from manager_admission_guard.domain.policy import (
    EXEMPT_LABEL,
    SWARM_TASK_LABEL,
    Caps,
    HostSignals,
    Policy,
    RunningContainer,
    StartedContainer,
    Verdict,
    counted,
    decide,
    tighter_caps,
)

CAPS = Caps(cpu_shares=128, nano_cpus=1_000_000_000, memory_bytes=1 << 30)
POLICY = Policy(
    max_adhoc=2,
    cpu_refuse_pct=85.0,
    memory_refuse_pct=10.0,
    min_swap_free_bytes=1 << 30,
    test_job_patterns=(re.compile(r"^pgtest-"), re.compile(r"-bench-")),
    caps=CAPS,
)
CALM = HostSignals(cpu_some_avg60=50.0, memory_some_avg60=0.5, swap_free_bytes=2 << 30)


def container(name: str = "romantic_nash", labels: dict[str, str] | None = None, memory: int = 0, nano: int = 0):
    return StartedContainer("abc123def456", name, "node:22-slim", labels or {}, memory, nano)


def test_swarm_task_is_ignored_even_under_pressure():
    hot = HostSignals(99.0, 60.0, 0)
    assert decide(POLICY, hot, container(labels={SWARM_TASK_LABEL: "t1"}), 9).verdict is Verdict.IGNORE


def test_exempt_label_is_left_alone():
    assert decide(POLICY, CALM, container(labels={EXEMPT_LABEL: "exempt"}), 9).verdict is Verdict.EXEMPT


def test_test_job_name_is_refused_on_a_calm_host():
    decision = decide(POLICY, CALM, container("pgtest-topicdeliv-1796733540"), 1)
    assert decision.verdict is Verdict.REFUSE
    assert "frost-fang" in decision.reason


def test_over_budget_is_refused():
    assert decide(POLICY, CALM, container(), 3).verdict is Verdict.REFUSE


def test_memory_pressure_refuses():
    assert decide(POLICY, HostSignals(50.0, 12.0, 2 << 30), container(), 1).verdict is Verdict.REFUSE


def test_low_swap_refuses():
    assert decide(POLICY, HostSignals(50.0, 0.0, 100 << 20), container(), 1).verdict is Verdict.REFUSE


def test_cpu_pressure_refuses():
    assert decide(POLICY, HostSignals(90.0, 0.0, 2 << 30), container(), 1).verdict is Verdict.REFUSE


def test_admit_applies_caps_without_loosening_job_limits():
    decision = decide(POLICY, CALM, container(memory=256 << 20, nano=2_000_000_000), 1)
    assert decision.verdict is Verdict.ADMIT
    assert decision.caps == Caps(cpu_shares=128, nano_cpus=0, memory_bytes=256 << 20)


def test_admit_unlimited_job_gets_default_caps():
    assert decide(POLICY, CALM, container(), 2).caps == CAPS


def test_buildx_builder_is_exempt_and_not_counted():
    policy = Policy(**{**POLICY.__dict__, "exempt_name_patterns": (re.compile(r"^buildx_buildkit_"),)})
    running = [
        RunningContainer("1", "buildx_buildkit_x", {}),
        RunningContainer("2", "silly_nightingale", {}),
        RunningContainer("3", "ops-helper", {EXEMPT_LABEL: "exempt"}),
        RunningContainer("4", "svc.1.abc", {SWARM_TASK_LABEL: "t"}),
    ]
    assert counted(policy, running) == 1
    assert decide(policy, CALM, container("buildx_buildkit_x"), 1).verdict is Verdict.EXEMPT


def test_job_cpu_limits_are_not_loosened():
    job = StartedContainer("i", "n", "img", {}, 0, 0, cpu_shares=64, cpu_quota=25_000, cpu_period=50_000)
    assert tighter_caps(job, CAPS) == Caps(cpu_shares=64, nano_cpus=0, memory_bytes=1 << 30)


def test_job_quota_above_cap_is_tightened():
    job = StartedContainer("i", "n", "img", {}, 0, 0, cpu_shares=2048, cpu_quota=400_000, cpu_period=100_000)
    assert tighter_caps(job, CAPS) == CAPS


def test_settings_reject_bad_regex_and_tiny_quota():
    import pydantic
    import pytest

    from manager_admission_guard.cli import Settings

    with pytest.raises(pydantic.ValidationError):
        Settings(test_job_patterns=["("])
    with pytest.raises(pydantic.ValidationError):
        Settings(cap_cpus_milli=5)


def test_quota_without_period_uses_the_kernel_default_period():
    job = StartedContainer("i", "n", "img", {}, 0, 0, cpu_quota=50_000, cpu_period=0)
    assert tighter_caps(job, CAPS).nano_cpus == 0
