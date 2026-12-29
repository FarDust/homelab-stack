//! A temporary tree, an index beside it and a clock one hour ahead.
//!
//! The clock makes every change time look settled, so a test need not wait two seconds before a directory counts as
//! unchanged. `Fixture::scan` waits a moment instead, so that a later change gets another timestamp.
#![allow(dead_code)]

use std::cell::{Cell, RefCell};
use std::collections::{BTreeMap, HashSet};
use std::io;
use std::os::unix::ffi::OsStrExt;
use std::path::{Path, PathBuf};
use std::time::Duration;

use disk_index::adapters::platform::{LocalHost, LocalTree, SystemClock};
use disk_index::adapters::store::Store;
use disk_index::application::budget::{Limits, Meter};
use disk_index::application::ports::{Clock, ReadError, TreeReader};
use disk_index::application::query::{self, MaxAge, Selection};
use disk_index::application::scan::{Outcome, ScanError, ScanResult, Scanner};
use disk_index::contract::{Protection, QueryAnswer, Status, Tree, TreeSums};
use disk_index::domain::facts::{DirStat, Listing};
use disk_index::domain::filesystem::Filesystem;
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

/// What the index says about one directory, without the ages.
pub type Facts = (u64, bool, Option<TreeSums>, Protection);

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
        self.attempt(reader, limits, reverify_percent, refresh, false)
            .unwrap()
    }

    pub fn attempt(
        &self,
        reader: &dyn TreeReader,
        limits: Limits,
        reverify_percent: f64,
        refresh: Option<&Path>,
        accept_new_filesystem: bool,
    ) -> Result<ScanResult, ScanError> {
        let mut store = Store::open(&self.db()).unwrap();
        let mut scanner = Scanner {
            reader,
            clock: &self.clock,
            host: &LocalHost,
            store: &mut store,
            limits,
            reverify_percent,
            accept_new_filesystem,
        };
        let outcome = match refresh {
            Some(path) => scanner.refresh(path.as_os_str().as_bytes()),
            None => scanner.scan(self.root().as_os_str().as_bytes()),
        };
        std::thread::sleep(Duration::from_millis(25));
        match outcome? {
            Outcome::Finished(result) => Ok(result),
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

    pub fn everything(&self) -> BTreeMap<String, Facts> {
        self.query(&self.root(), u32::MAX)
            .1
            .trees
            .into_iter()
            .map(facts)
            .collect()
    }

    /// The same from an index that starts empty.
    pub fn everything_from_scratch(&self) -> BTreeMap<String, Facts> {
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
            accept_new_filesystem: false,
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
            .map(facts)
            .collect()
    }
}

fn facts(tree: Tree) -> (String, Facts) {
    (
        tree.path.base64,
        (tree.inode, tree.complete, tree.sums, tree.protection),
    )
}

/// The real filesystem with a change or a boundary that a test cannot make without privileges or luck.
#[derive(Default)]
pub struct Altered {
    pub mounts: Vec<PathBuf>,
    /// Another filesystem starts here and no mount says so.
    pub foreign: Option<PathBuf>,
    pub vanishes: Option<PathBuf>,
    /// Panics at the listing after this many.
    pub fails_after: Option<Cell<u32>>,
    /// After this many listings the disk of this root is gone, and an empty directory is in its place.
    pub unmounts_after: Option<(PathBuf, Cell<u32>)>,
    /// Changes the filesystem the root seems to be on.
    pub place: RefCell<Option<Filesystem>>,
}

impl Altered {
    pub fn new() -> Self {
        Self::default()
    }

    fn is_foreign(&self, path: &[u8]) -> bool {
        self.foreign.as_ref().is_some_and(|foreign| {
            Path::new(std::ffi::OsStr::from_bytes(path)).starts_with(foreign)
        })
    }

    fn is_unmounted(&self, path: &[u8]) -> bool {
        self.unmounts_after.as_ref().is_some_and(|(root, left)| {
            left.get() == 0 && Path::new(std::ffi::OsStr::from_bytes(path)).starts_with(root)
        })
    }
}

impl TreeReader for Altered {
    fn stat_dir(&self, path: &[u8]) -> Result<DirStat, ReadError> {
        if self.is_unmounted(path) {
            let (root, _) = self.unmounts_after.as_ref().unwrap();
            if path != root.as_os_str().as_bytes() {
                return Err(ReadError::Vanished);
            }
        }
        let mut stat = LocalTree.stat_dir(path)?;
        if self.is_foreign(path) || self.is_unmounted(path) {
            stat.dev += 1;
        }
        Ok(stat)
    }

    fn list(&self, path: &[u8], dev: u64, meter: &mut Meter<'_>) -> Result<Listing, ReadError> {
        for mount in &self.mounts {
            assert_ne!(path, mount.as_os_str().as_bytes(), "a mount was touched");
        }
        if self.is_foreign(path) {
            return Err(ReadError::OtherFilesystem);
        }
        if self.is_unmounted(path) {
            return Err(ReadError::Vanished);
        }
        if let Some((_, left)) = &self.unmounts_after {
            left.set(left.get() - 1);
        }
        if let Some(gone) = &self.vanishes
            && path == gone.as_os_str().as_bytes()
        {
            std::fs::remove_dir_all(gone).unwrap();
        }
        if let Some(left) = &self.fails_after {
            if left.get() == 0 {
                panic!("the scan is killed here");
            }
            left.set(left.get() - 1);
        }
        LocalTree.list(path, dev, meter)
    }

    fn mount_points(&self) -> io::Result<HashSet<Vec<u8>>> {
        Ok(self
            .mounts
            .iter()
            .map(|path| path.as_os_str().as_bytes().to_vec())
            .collect())
    }

    fn filesystem(&self, path: &[u8], dev: u64) -> io::Result<Filesystem> {
        match &*self.place.borrow() {
            Some(place) => Ok(place.clone()),
            None => LocalTree.filesystem(path, dev),
        }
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
