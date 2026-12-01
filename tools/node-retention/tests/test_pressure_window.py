import pytest

from node_retention.domain.pressure_window import CounterSnapshot, DiskCounters, PressureUnknown, calculate_window


def sample(t=0.0, incoming=10, outgoing=20, disks=None):
    return CounterSnapshot(t, incoming, outgoing, disks if disks is not None else {"dm-1": DiskCounters(5, 7, 10, 20)})


def test_one_interval_computes_swap_and_await():
    result = calculate_window(sample(), sample(5.0, 13, 24, {"dm-1": DiskCounters(7, 8, 16, 23)}), {"dm-1"})
    assert (result.swap_in, result.swap_out, result.await_ms["dm-1"]) == (3, 4, 3.0)


@pytest.mark.parametrize("last", [sample(5, 9), sample(5, outgoing=19), sample(3), sample(8), sample(5, disks={}), sample(5, disks={"dm-1": DiskCounters(4, 7, 10, 20)}), sample(5, disks={"dm-1": DiskCounters(5, 7, 11, 20)})])
def test_incomplete_reset_or_stale_window_is_unknown(last):
    with pytest.raises(PressureUnknown):
        calculate_window(sample(), last, {"dm-1"})


def test_zero_io_is_explicitly_measured():
    assert calculate_window(sample(), sample(5), {"dm-1"}).await_ms == {"dm-1": 0.0}


def test_multiple_devices_use_same_window():
    first = sample(disks={"a": DiskCounters(1, 2, 3, 4), "b": DiskCounters(5, 6, 7, 8)})
    last = sample(5, disks={"a": DiskCounters(2, 2, 13, 4), "b": DiskCounters(5, 8, 7, 12)})
    assert calculate_window(first, last, {"a", "b"}).await_ms == {"a": 10.0, "b": 2.0}

def test_cold_swap_accepts_only_measured_low_activity_and_headroom():
    from node_retention.domain.pressure_window import AdmissionLimits, PressureWindow, pressure_refusal
    limits = AdmissionLimits(10, 40, 20, 1280, 1280, 3000, 3000, 3000, 1000, 1000, 9000, 1000, {"disk": 40})
    data = dict(memory_psi=0.0, cpu_psi=0.0, io_full_psi=0.0, headroom_kb=5000,
                swap_free_kb=0, shm_used_kb=7000, shm_free_kb=2000, limits=limits)
    assert pressure_refusal(**data, window=PressureWindow(0, 0, {"disk": 0.0}, 5.0)) is None
    assert pressure_refusal(**data, window=PressureWindow(1280, 0, {"disk": 0.0}, 5.0)) is not None
    assert pressure_refusal(**data, window=PressureWindow(0, 1280, {"disk": 0.0}, 5.0)) is not None
    assert pressure_refusal(**data, window=PressureWindow(0, 0, {"disk": 40.0}, 5.0)) is not None
    data["shm_used_kb"] = 8001
    assert pressure_refusal(**data, window=PressureWindow(0, 0, {"disk": 0.0}, 5.0)) is not None


def test_invalid_policy_limits_are_unknown():
    from node_retention.domain.pressure_window import AdmissionLimits
    with pytest.raises(PressureUnknown):
        AdmissionLimits(10, 40, 20, 1280, 1280, 3000, 3000, 3000, -1, 1000, 9000, 1000, {"disk": 40})

@pytest.mark.parametrize("field,value", [("headroom_kb", float("nan")), ("shm_used_kb", float("nan")), ("shm_free_kb", float("inf")), ("swap_free_kb", True)])
def test_invalid_capacity_observation_is_unknown(field, value):
    from node_retention.domain.pressure_window import AdmissionLimits, PressureWindow, pressure_refusal
    limits = AdmissionLimits(10, 40, 20, 1280, 1280, 3000, 3000, 3000, 1000, 1000, 9000, 1000, {"disk": 40})
    data = dict(memory_psi=0.0, cpu_psi=0.0, io_full_psi=0.0, headroom_kb=5000,
                swap_free_kb=0, shm_used_kb=7000, shm_free_kb=2000, limits=limits,
                window=PressureWindow(0, 0, {"disk": 0.0}, 5.0))
    data[field] = value
    with pytest.raises(PressureUnknown):
        pressure_refusal(**data)


@pytest.mark.parametrize("window", [(-1, 0, 0.0, 5), (0, -1, 0.0, 5), (0, 0, float("nan"), 5), (0, 0, 0.0, 8), (True, 0, 0.0, 5)])
def test_invalid_window_is_unknown(window):
    from node_retention.domain.pressure_window import AdmissionLimits, PressureWindow, pressure_refusal
    limits = AdmissionLimits(10, 40, 20, 1280, 1280, 3000, 3000, 3000, 1000, 1000, 9000, 1000, {"disk": 40})
    with pytest.raises(PressureUnknown):
        pressure_refusal(memory_psi=0, cpu_psi=0, io_full_psi=0, headroom_kb=5000,
            swap_free_kb=0, shm_used_kb=7000, shm_free_kb=2000, limits=limits,
            window=PressureWindow(window[0], window[1], {"disk": window[2]}, window[3]))

def test_shm_free_uses_own_limit_not_job_limit():
    from node_retention.domain.pressure_window import AdmissionLimits, PressureWindow, pressure_refusal
    limits = AdmissionLimits(10, 40, 20, 1280, 1280, 3000, 3000, 3000, 1000, 1000, 9000, 3000, {"disk": 40})
    reason = pressure_refusal(memory_psi=0, cpu_psi=0, io_full_psi=0, headroom_kb=5000,
        swap_free_kb=4000, shm_used_kb=7000, shm_free_kb=2000, limits=limits,
        window=PressureWindow(0, 0, {"disk": 0.0}, 5.0))
    assert reason == "tmpfs capacity"
