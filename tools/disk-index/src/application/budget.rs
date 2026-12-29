//! Time, amount and rate limits for filesystem calls.

use std::time::Duration;

use super::ports::Clock;

#[derive(Clone, Copy, Debug, Default)]
pub struct Limits {
    pub seconds: Option<u64>,
    pub calls: Option<u64>,
    pub calls_per_second: Option<u32>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum StopReason {
    TimeBudget,
    CallBudget,
}

/// Counts of the filesystem calls of one run.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct Calls {
    pub stats: u64,
    pub listings: u64,
}

impl Calls {
    pub fn total(&self) -> u64 {
        self.stats + self.listings
    }
}

pub struct Meter<'a> {
    clock: &'a dyn Clock,
    limits: Limits,
    started: Duration,
    next_call: Duration,
    calls: Calls,
    stopped: Option<StopReason>,
}

impl<'a> Meter<'a> {
    pub fn new(clock: &'a dyn Clock, limits: Limits) -> Self {
        Self {
            clock,
            limits,
            started: clock.monotonic(),
            next_call: Duration::ZERO,
            calls: Calls::default(),
            stopped: None,
        }
    }

    pub fn calls(&self) -> Calls {
        self.calls
    }

    pub fn stopped(&self) -> Option<StopReason> {
        self.stopped
    }

    pub fn elapsed(&self) -> Duration {
        self.clock.monotonic().saturating_sub(self.started)
    }

    /// Before one stat call. `false` means: do not make it.
    #[must_use]
    pub fn stat(&mut self) -> bool {
        let allowed = self.admit();
        self.calls.stats += u64::from(allowed);
        allowed
    }

    /// Before opening and listing one directory. `false` means: do not do it.
    #[must_use]
    pub fn listing(&mut self) -> bool {
        let allowed = self.admit();
        self.calls.listings += u64::from(allowed);
        allowed
    }

    fn admit(&mut self) -> bool {
        if self.stopped.is_some() {
            return false;
        }
        let now = self.clock.monotonic();
        let elapsed = now.saturating_sub(self.started);
        if self
            .limits
            .seconds
            .is_some_and(|limit| elapsed.as_secs() >= limit)
        {
            self.stopped = Some(StopReason::TimeBudget);
            return false;
        }
        if self
            .limits
            .calls
            .is_some_and(|limit| self.calls.total() >= limit)
        {
            self.stopped = Some(StopReason::CallBudget);
            return false;
        }
        if let Some(rate) = self.limits.calls_per_second.filter(|rate| *rate > 0) {
            if now < self.next_call {
                self.clock.sleep(self.next_call - now);
            }
            // Time that was not used is not saved up, except for a tenth of a second of scheduling noise.
            let earliest = now.saturating_sub(Duration::from_millis(100));
            self.next_call = self.next_call.max(earliest) + Duration::from_secs(1) / rate;
        }
        true
    }
}

#[cfg(test)]
mod tests {
    use std::cell::Cell;

    use super::*;

    #[derive(Default)]
    struct FakeClock(Cell<Duration>);

    impl Clock for FakeClock {
        fn now_ns(&self) -> i64 {
            0
        }
        fn monotonic(&self) -> Duration {
            self.0.get()
        }
        fn sleep(&self, time: Duration) {
            self.0.set(self.0.get() + time);
        }
    }

    #[test]
    fn the_rate_holds_over_many_calls() {
        let clock = FakeClock(Cell::new(Duration::from_secs(100)));
        let limits = Limits {
            calls_per_second: Some(50),
            ..Limits::default()
        };
        let mut meter = Meter::new(&clock, limits);
        for _ in 0..500 {
            assert!(meter.stat());
        }
        let took = meter.elapsed().as_secs_f64();
        assert!((9.8..=10.1).contains(&took), "{took}");
    }

    #[test]
    fn a_limit_stops_every_later_call() {
        let clock = FakeClock::default();
        let limits = Limits {
            calls: Some(2),
            ..Limits::default()
        };
        let mut meter = Meter::new(&clock, limits);
        assert!(meter.stat() && meter.listing());
        assert!(!meter.stat() && !meter.listing());
        assert_eq!(meter.stopped(), Some(StopReason::CallBudget));
        assert_eq!(meter.calls().total(), 2);
    }

    #[test]
    fn the_time_budget_stops() {
        let clock = FakeClock::default();
        let limits = Limits {
            seconds: Some(5),
            ..Limits::default()
        };
        let mut meter = Meter::new(&clock, limits);
        assert!(meter.stat());
        clock.sleep(Duration::from_secs(5));
        assert!(!meter.stat());
        assert_eq!(meter.stopped(), Some(StopReason::TimeBudget));
    }
}
