"""Validate one correlated host pressure window for admission."""
from dataclasses import dataclass
from math import isfinite


class PressureUnknown(ValueError):
    """Required pressure data was incomplete, inconsistent, or stale."""


@dataclass(frozen=True)
class DiskCounters:
    reads: int
    writes: int
    read_ms: int
    write_ms: int


@dataclass(frozen=True)
class CounterSnapshot:
    monotonic: float
    swap_in: int
    swap_out: int
    disks: dict[str, DiskCounters]


@dataclass(frozen=True)
class PressureWindow:
    swap_in: int
    swap_out: int
    await_ms: dict[str, float]
    seconds: float


def calculate_window(first: CounterSnapshot, last: CounterSnapshot, devices: set[str]) -> PressureWindow:
    """Compute deltas from a shared interval, rejecting reset and missing devices."""
    duration = last.monotonic - first.monotonic
    if not isfinite(duration) or not 4.9 <= duration <= 7.0:
        raise PressureUnknown("counter window duration outside 4.9-7.0 seconds")
    if not devices or set(first.disks) != devices or set(last.disks) != devices:
        raise PressureUnknown("required block-device counters missing or changed")
    if min(first.swap_in, first.swap_out, last.swap_in, last.swap_out) < 0:
        raise PressureUnknown("negative swap counter")
    if last.swap_in < first.swap_in or last.swap_out < first.swap_out:
        raise PressureUnknown("swap counter reset")
    awaits = {}
    for name in sorted(devices):
        old, new = first.disks[name], last.disks[name]
        a = (old.reads, old.writes, old.read_ms, old.write_ms)
        b = (new.reads, new.writes, new.read_ms, new.write_ms)
        if min(*a, *b) < 0 or any(y < x for x, y in zip(a, b, strict=True)):
            raise PressureUnknown(f"block-device counter reset: {name}")
        operations = new.reads + new.writes - old.reads - old.writes
        elapsed_ms = new.read_ms + new.write_ms - old.read_ms - old.write_ms
        if operations == 0 and elapsed_ms != 0:
            raise PressureUnknown(f"inconsistent block-device counters: {name}")
        awaits[name] = elapsed_ms / operations if operations else 0.0
    return PressureWindow(last.swap_in-first.swap_in, last.swap_out-first.swap_out, awaits, duration)


@dataclass(frozen=True)
class AdmissionLimits:
    memory_psi: float
    cpu_psi: float
    io_full_psi: float
    swapout_pages: int
    swapin_pages: int
    swap_free_cold_kb: int
    min_headroom_kb: int
    cold_headroom_kb: int
    job_kb: int
    shm_reserve_kb: int
    shm_budget_kb: int
    shm_min_free_kb: int
    await_limits_ms: dict[str, float]

    def __post_init__(self) -> None:
        psi = (self.memory_psi, self.cpu_psi, self.io_full_psi)
        if any(type(x) not in (int, float) or not isfinite(x) or not 0 < x <= 100 for x in psi):
            raise PressureUnknown("invalid PSI limits")
        values = (self.swapout_pages, self.swapin_pages, self.swap_free_cold_kb,
                  self.min_headroom_kb, self.cold_headroom_kb, self.job_kb,
                  self.shm_reserve_kb, self.shm_budget_kb, self.shm_min_free_kb)
        if any(type(x) is not int or x <= 0 for x in values):
            raise PressureUnknown("capacity limits must be positive integers")
        if not self.await_limits_ms or any(type(x) not in (int, float) or not isfinite(x) or x <= 0 for x in self.await_limits_ms.values()):
            raise PressureUnknown("invalid device await limits")


def pressure_refusal(*, memory_psi: float, cpu_psi: float, io_full_psi: float,
                     headroom_kb: int, swap_free_kb: int, shm_used_kb: int,
                     shm_free_kb: int, window: PressureWindow, limits: AdmissionLimits) -> str | None:
    """Assess one complete observation; a pass is not an aggregate reservation."""
    if set(window.await_ms) != set(limits.await_limits_ms) or not limits.await_limits_ms:
        raise PressureUnknown("device policy does not match measured devices")
    for value in (memory_psi, cpu_psi, io_full_psi):
        if type(value) not in (int, float) or not isfinite(value) or not 0 <= value <= 100:
            raise PressureUnknown("invalid observed PSI")
    capacities = (headroom_kb, swap_free_kb, shm_used_kb, shm_free_kb, window.swap_in, window.swap_out)
    if any(type(x) is not int or x < 0 for x in capacities):
        raise PressureUnknown("invalid capacity or swap observation")
    if type(window.seconds) not in (int, float) or not isfinite(window.seconds) or not 4.9 <= window.seconds <= 7.0:
        raise PressureUnknown("invalid observation window")
    if any(type(value) not in (int, float) or not isfinite(value) or value < 0 for value in window.await_ms.values()):
        raise PressureUnknown("invalid device await observation")
    if memory_psi >= limits.memory_psi or cpu_psi >= limits.cpu_psi or io_full_psi >= limits.io_full_psi:
        return "pressure threshold"
    if window.swap_out >= limits.swapout_pages:
        return "swap-out threshold"
    if any(window.await_ms[d] >= limit for d, limit in limits.await_limits_ms.items()):
        return "device await threshold"
    if headroom_kb - limits.job_kb < limits.min_headroom_kb:
        return "memory headroom"
    if swap_free_kb < limits.swap_free_cold_kb and (window.swap_in >= limits.swapin_pages or headroom_kb - limits.job_kb < limits.cold_headroom_kb):
        return "cold-swap pressure or headroom"
    if shm_used_kb + limits.shm_reserve_kb > limits.shm_budget_kb or shm_free_kb < limits.shm_min_free_kb:
        return "tmpfs capacity"
    return None
