//! A temporary tree, an index beside it and a clock one hour ahead.
//!
//! The clock makes every change time look settled, so a test need not wait two seconds before a directory counts as
//! unchanged. `Fixture::scan` waits a moment instead, so that a later change gets another timestamp.
#![allow(dead_code)]

use std::collections::BTreeMap;
use std::os::unix::ffi::OsStrExt;
use std::path::{Path, PathBuf};
use std::time::Duration;

use disk_index::adapters::platform::{LocalHost, LocalTree, SystemClock};
use disk_index::adapters::store::Store;
use disk_index::application::budget::Limits;
use disk_index::application::ports::{Clock, TreeReader};
use disk_index::application::query::{self, MaxAge, Selection};
use disk_index::application::scan::{Outcome, ScanResult, Scanner};
use disk_index::contract::{QueryAnswer, Status, Tree, TreeSums};
use tempfile::TempDir;

pub struct SettledClock(pub SystemClock);

impl Clock for SettledClock {
    fn now_ns(&self) -> i64 {
        self.0.now_ns() + 3_600_000_000_000
    }
    fn monotonic(&self) -> Duration {
        self.0.monotonic()
    }
    fn sleep(&self, time: Duration) {
        self.0.sleep(time);
    }
}

pub struct Fixture {
    space: TempDir,
    pub clock: SettledClock,
}

pub const ANY_AGE: MaxAge = MaxAge {
    structure_seconds: i64::MAX,
    files_seconds: i64::MAX,
};

impl Fixture {
    pub fn new() -> Self {
        let space = tempfile::tempdir().unwrap();
        std::fs::create_dir(space.path().join("tree")).unwrap();
        Self {
            space,
            clock: SettledClock(SystemClock::default()),
        }
    }

    pub fn root(&self) -> PathBuf {
        self.space.path().join("tree")
    }

    pub fn db(&self) -> PathBuf {
        self.space.path().join("index.sqlite")
    }

    pub fn path(&self, below: &str) -> PathBuf {
        self.root().join(below)
    }

    pub fn dir(&self, below: &str) -> PathBuf {
        let path = self.path(below);
        std::fs::create_dir_all(&path).unwrap();
        path
    }

    pub fn file(&self, below: &str, bytes: usize) -> PathBuf {
        let path = self.path(below);
        std::fs::create_dir_all(path.parent().unwrap()).unwrap();
        std::fs::write(&path, vec![7; bytes]).unwrap();
        path
    }

    pub fn run(
        &self,
        reader: &dyn TreeReader,
        limits: Limits,
        reverify_percent: f64,
        refresh: Option<&Path>,
    ) -> ScanResult {
        let mut store = Store::open(&self.db()).unwrap();
        let mut scanner = Scanner {
            reader,
            clock: &self.clock,
            host: &LocalHost,
            store: &mut store,
            limits,
            reverify_percent,
        };
        let outcome = match refresh {
            Some(path) => scanner.refresh(path.as_os_str().as_bytes()),
            None => scanner.scan(self.root().as_os_str().as_bytes()),
        };
        std::thread::sleep(Duration::from_millis(25));
        match outcome.unwrap() {
            Outcome::Finished(result) => result,
            Outcome::AlreadyRunning { .. } => panic!("no other scan runs"),
        }
    }

    /// A scan without limits and without measuring unchanged directories again.
    pub fn scan(&self) -> ScanResult {
        self.run(&LocalTree, Limits::default(), 0.0, None)
    }

    pub fn refresh(&self, path: &Path) -> ScanResult {
        self.run(&LocalTree, Limits::default(), 0.0, Some(path))
    }

    pub fn query(&self, path: &Path, depth: u32) -> (Status, QueryAnswer) {
        let store = Store::open_read_only(&self.db()).unwrap();
        let selection = Selection {
            depth,
            min_allocated: 0,
            limit: usize::MAX,
            large_files: 100,
        };
        let path = path.as_os_str().as_bytes();
        query::query(&store, path, &selection, &ANY_AGE, self.clock.now_ns()).unwrap()
    }

    pub fn tree(&self, path: &Path) -> Tree {
        self.query(path, 0).1.trees.remove(0)
    }

    pub fn sums(&self, path: &Path) -> TreeSums {
        self.tree(path).sums.unwrap()
    }

    /// Everything the index says, without the ages.
    pub fn everything(&self) -> BTreeMap<String, (u64, bool, Option<TreeSums>)> {
        self.query(&self.root(), u32::MAX)
            .1
            .trees
            .into_iter()
            .map(|tree| (tree.path.base64, (tree.inode, tree.complete, tree.sums)))
            .collect()
    }

    /// The same from an index that starts empty.
    pub fn everything_from_scratch(&self) -> BTreeMap<String, (u64, bool, Option<TreeSums>)> {
        let fresh = Self {
            space: tempfile::tempdir().unwrap(),
            clock: SettledClock(SystemClock::default()),
        };
        let mut store = Store::open(&fresh.db()).unwrap();
        let mut scanner = Scanner {
            reader: &LocalTree,
            clock: &fresh.clock,
            host: &LocalHost,
            store: &mut store,
            limits: Limits::default(),
            reverify_percent: 0.0,
        };
        scanner.scan(self.root().as_os_str().as_bytes()).unwrap();
        let selection = Selection {
            depth: u32::MAX,
            min_allocated: 0,
            limit: usize::MAX,
            large_files: 0,
        };
        let root = self.root();
        let path = root.as_os_str().as_bytes();
        query::query(&store, path, &selection, &ANY_AGE, fresh.clock.now_ns())
            .unwrap()
            .1
            .trees
            .into_iter()
            .map(|tree| (tree.path.base64, (tree.inode, tree.complete, tree.sums)))
            .collect()
    }
}

/// Allocated bytes as coreutils counts them: one filesystem, every inode once.
pub fn du(path: &Path) -> i64 {
    let output = std::process::Command::new("du")
        .args(["-s", "-x", "--block-size=1"])
        .arg(path)
        .output()
        .unwrap();
    assert!(output.status.success());
    let text = String::from_utf8_lossy(&output.stdout);
    text.split_whitespace().next().unwrap().parse().unwrap()
}
