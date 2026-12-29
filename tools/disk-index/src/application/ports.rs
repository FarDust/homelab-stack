//! What the use cases need from the outside.

use std::collections::HashSet;
use std::io;
use std::time::Duration;

use super::budget::Meter;
use crate::domain::facts::{DirStat, Listing};
use crate::domain::filesystem::Filesystem;

#[derive(Debug, thiserror::Error)]
pub enum ReadError {
    /// Gone, or no longer a directory.
    #[error("the directory disappeared or was replaced")]
    Vanished,
    #[error("permission denied")]
    Denied,
    #[error("the budget ran out")]
    Stopped,
    #[error("the directory belongs to another filesystem")]
    OtherFilesystem,
    #[error("{0}")]
    Failed(#[from] io::Error),
}

pub trait TreeReader {
    /// Identity and times of a directory, without following a link in the last name.
    fn stat_dir(&self, path: &[u8]) -> Result<DirStat, ReadError>;

    /// Reads one directory of the filesystem `dev` and measures its entries. Every filesystem call is charged to `meter`,
    /// which may stop it. A directory of another filesystem is not read.
    fn list(&self, path: &[u8], dev: u64, meter: &mut Meter<'_>) -> Result<Listing, ReadError>;

    /// The filesystem that holds `path`, whose device number is `dev`.
    fn filesystem(&self, path: &[u8], dev: u64) -> io::Result<Filesystem>;

    /// Every place where another filesystem (or a bind mount) starts, so that no call ever touches one.
    fn mount_points(&self) -> io::Result<HashSet<Vec<u8>>>;
}

pub trait Clock {
    fn now_ns(&self) -> i64;
    fn monotonic(&self) -> Duration;
    fn sleep(&self, time: Duration);
}

/// Names a process so that a reused number is not mistaken for it.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ProcessId {
    pub boot_id: String,
    pub pid: i64,
    pub started: i64,
}

pub trait Host {
    fn name(&self) -> io::Result<String>;
    fn this_process(&self) -> io::Result<ProcessId>;
    fn is_running(&self, process: &ProcessId) -> bool;
    /// The physical disks below a device: two volumes on one disk share its heads.
    fn disks(&self, dev: u64) -> Vec<String>;
    /// Bytes this process made the disks read so far, when the host says it.
    fn bytes_read(&self) -> Option<u64>;
}
