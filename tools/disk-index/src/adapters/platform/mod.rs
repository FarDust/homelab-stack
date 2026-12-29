//! Every call that depends on the operating system. Linux is implemented; another system answers `Unsupported`.

use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use crate::application::ports::Clock;

#[cfg(target_os = "linux")]
mod linux;
#[cfg(target_os = "linux")]
pub use linux::{LocalHost, LocalTree, lower_priority, os_bytes, os_string, restrict_new_files};

#[cfg(not(target_os = "linux"))]
mod unsupported;
#[cfg(not(target_os = "linux"))]
pub use unsupported::{
    LocalHost, LocalTree, lower_priority, os_bytes, os_string, restrict_new_files,
};

pub struct SystemClock(Instant);

impl Default for SystemClock {
    fn default() -> Self {
        Self(Instant::now())
    }
}

impl Clock for SystemClock {
    fn now_ns(&self) -> i64 {
        let since = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap_or_default();
        i64::try_from(since.as_nanos()).unwrap_or(i64::MAX)
    }

    fn monotonic(&self) -> Duration {
        self.0.elapsed()
    }

    fn sleep(&self, time: Duration) {
        std::thread::sleep(time);
    }
}
