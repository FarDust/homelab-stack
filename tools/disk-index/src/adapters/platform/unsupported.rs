//! Lets the crate compile, and its rules be checked, on a system without a scanner yet.

use std::collections::HashSet;
use std::ffi::{OsStr, OsString};
use std::io;

use crate::application::budget::Meter;
use crate::application::ports::{Host, ProcessId, ReadError, TreeReader};
use crate::domain::facts::{DirStat, Listing};
use crate::domain::filesystem::Filesystem;

fn unsupported<T>() -> io::Result<T> {
    Err(io::Error::new(
        io::ErrorKind::Unsupported,
        "disk-index scans Linux filesystems only",
    ))
}

#[derive(Default)]
pub struct LocalTree;

impl TreeReader for LocalTree {
    fn stat_dir(&self, _path: &[u8]) -> Result<DirStat, ReadError> {
        Ok(unsupported()?)
    }

    fn list(&self, _path: &[u8], _dev: u64, _meter: &mut Meter<'_>) -> Result<Listing, ReadError> {
        Ok(unsupported()?)
    }

    fn filesystem(&self, _path: &[u8], _dev: u64) -> io::Result<Filesystem> {
        unsupported()
    }

    fn mount_points(&self) -> io::Result<HashSet<Vec<u8>>> {
        unsupported()
    }
}

pub struct LocalHost;

impl Host for LocalHost {
    fn name(&self) -> io::Result<String> {
        unsupported()
    }

    fn this_process(&self) -> io::Result<ProcessId> {
        unsupported()
    }

    fn is_running(&self, _process: &ProcessId) -> bool {
        false
    }

    fn disks(&self, _dev: u64) -> Vec<String> {
        Vec::new()
    }

    fn bytes_read(&self) -> Option<u64> {
        None
    }
}

pub fn lower_priority() -> io::Result<()> {
    unsupported()
}

pub fn restrict_new_files() {}

pub fn os_bytes(value: &OsStr) -> Vec<u8> {
    value.as_encoded_bytes().to_vec()
}

pub fn os_string(bytes: Vec<u8>) -> Option<OsString> {
    String::from_utf8(bytes).ok().map(OsString::from)
}
