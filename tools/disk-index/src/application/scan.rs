//! Brings the index up to date.
//!
//! A scan has three steps. It compares every known directory with its stored inode and times and lists the changed
//! ones; it lists the directories nobody listed yet; and it measures a share of the unchanged ones again, because a
//! file that grows does not change its directory. As decided in docs/adr/disk_index_adr.md.
//!
//! Nothing is written unless the root still lies on the filesystem it was indexed on: a disk that is not mounted looks
//! like an empty directory.

use std::collections::{HashMap, HashSet};
use std::time::Duration;

use serde::{Deserialize, Serialize};

use super::budget::{Calls, Limits, Meter, StopReason};
use super::ports::{Clock, Host, ReadError, TreeReader};
use crate::adapters::store::{
    Changes, Claim, ClaimRequest, Finish, Pass, PassEnd, RootRow, ScanKind, ScanState, Store,
    StoreError,
};
use crate::domain::facts::{DirStat, DirState, FileRows};
use crate::domain::filesystem::Filesystem;
use crate::domain::forest::{Forest, Index};
use crate::domain::paths::{join, relative};
use crate::domain::rollup::roll_up;

/// An interrupted pass older than this starts again, so that "as of" cannot fall behind without end.
const MAX_PASS_AGE_NS: i64 = 24 * 3600 * 1_000_000_000;
/// A crash loses at most this much work.
const FLUSH_EVERY: Duration = Duration::from_secs(5);
const FLUSH_DIRECTORIES: usize = 20_000;

#[derive(Debug, thiserror::Error)]
pub enum ScanError {
    #[error("{0} is not a directory (a link is not followed)")]
    NotADirectory(String),
    #[error("permission denied: {0}")]
    Denied(String),
    #[error("{0} is on another filesystem than its indexed root")]
    OtherFilesystem(String),
    #[error(
        "{root} is not on the filesystem it was indexed on; the index keeps what it knows and calls it stale. \
         Indexed: {expected}. Now: {found}. Mount the disk and scan again, or run `disk-index scan` with \
         --accept-new-filesystem to replace what is known"
    )]
    FilesystemChanged {
        root: String,
        expected: String,
        found: String,
    },
    #[error(
        "{0} went away or was replaced while it was read; the index keeps what it knows and calls it stale"
    )]
    FilesystemLost(String),
    #[error("no indexed root holds {0}; run `disk-index scan --root` first")]
    NotIndexed(String),
    #[error("the index names no root for this scan")]
    LostRoot,
    #[error("filesystem: {0}")]
    Io(#[from] std::io::Error),
    #[error(transparent)]
    Store(#[from] StoreError),
    #[error("scan report: {0}")]
    Report(#[from] serde_json::Error),
}

/// What one run did. Stored with the scan and part of its answer.
#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize, schemars::JsonSchema)]
pub struct Counters {
    /// Directories compared with the index by one stat call.
    pub directories_checked: u64,
    /// Of those, the ones that needed no listing.
    pub directories_unchanged: u64,
    /// Directories read and measured entry by entry.
    pub directories_listed: u64,
    /// Unchanged directories measured again in this run, and how many the share asked for.
    pub directories_reverified: u64,
    pub reverification_planned: u64,
    /// Unchanged directories measured again because one of their files got a second name elsewhere.
    pub directories_relinked: u64,
    /// Entries that disappeared while they were read.
    pub vanished: u64,
    pub stat_calls: u64,
    pub listing_calls: u64,
    pub elapsed_ms: u64,
    /// Bytes the disks delivered to this process; absent when the system does not say.
    pub disk_read_bytes: Option<u64>,
}

#[derive(Debug)]
pub struct ScanResult {
    pub complete: bool,
    pub stopped: Option<StopReason>,
    /// Known directories that this run did not get to.
    pub unvisited: u64,
    pub counters: Counters,
}

#[derive(Debug)]
pub enum Outcome {
    Finished(ScanResult),
    AlreadyRunning { pid: i64, started_at_ns: i64 },
}

pub struct Scanner<'a> {
    pub reader: &'a dyn TreeReader,
    pub clock: &'a dyn Clock,
    pub host: &'a dyn Host,
    pub store: &'a mut Store,
    pub limits: Limits,
    /// Percent of the known directories that a scan measures again although they look unchanged.
    pub reverify_percent: f64,
    /// Replaces what is known when the root lies on another filesystem now.
    pub accept_new_filesystem: bool,
}

/// Where a root is now.
struct Place {
    top: DirStat,
    filesystem: Filesystem,
    replaced: bool,
}

fn show(path: &[u8]) -> String {
    String::from_utf8_lossy(path).into_owned()
}

impl<'a> Scanner<'a> {
    pub fn scan(&mut self, root: &[u8]) -> Result<Outcome, ScanError> {
        let known = self
            .store
            .roots()?
            .into_iter()
            .find(|known| known.path == root);
        let place = self.place(root, known.as_ref(), self.accept_new_filesystem)?;
        let top = place.top;
        let request = ClaimRequest {
            kind: ScanKind::Scan,
            root,
            dev: top.dev,
            filesystem: &place.filesystem,
            replace: place.replaced,
            now_ns: self.clock.now_ns(),
        };
        let (scan_id, root_id) = match self.store.claim(self.host, &request)? {
            Claim::Granted { scan_id, root_id } => (scan_id, root_id),
            Claim::Busy { pid, started_at_ns } => {
                return Ok(Outcome::AlreadyRunning { pid, started_at_ns });
            }
        };
        let result = self.scan_claimed(scan_id, root_id, &top);
        self.release(scan_id, root_id, result)
    }

    /// Finds the root and compares its filesystem with the indexed one. A known root that is not there stays in the index
    /// and is marked.
    fn place(
        &self,
        path: &[u8],
        known: Option<&RootRow>,
        accept_new: bool,
    ) -> Result<Place, ScanError> {
        let place = self.look(path, known, accept_new);
        if let (Err(_), Some(known)) = (&place, known) {
            self.store.mark_unavailable(known.id, self.clock.now_ns())?;
        }
        place
    }

    fn look(
        &self,
        path: &[u8],
        known: Option<&RootRow>,
        accept_new: bool,
    ) -> Result<Place, ScanError> {
        let top = self.top(path)?;
        let filesystem = self.reader.filesystem(path, top.dev)?;
        let expected = known
            .and_then(|known| known.filesystem.as_ref())
            .filter(|expected| !expected.is_same(&filesystem));
        match expected {
            Some(expected) if !accept_new => Err(ScanError::FilesystemChanged {
                root: show(path),
                expected: expected.describe(),
                found: filesystem.describe(),
            }),
            replaced => Ok(Place {
                top,
                replaced: replaced.is_some(),
                filesystem,
            }),
        }
    }

    /// Measures every directory of one tree again, whatever the index knows.
    pub fn refresh(&mut self, path: &[u8]) -> Result<Outcome, ScanError> {
        let root = self
            .store
            .root_of(path)?
            .ok_or_else(|| ScanError::NotIndexed(show(path)))?;
        let place = self.place(&root.path, Some(&root), false)?;
        let top = place.top;
        let mounts = self.reader.mount_points()?;
        let mut names = Vec::new();
        let mut current = root.path.clone();
        for name in relative(&root.path, path).unwrap_or_default() {
            current = join(&current, name);
            let stat = self.top(&current)?;
            if stat.dev != top.dev || mounts.contains(&current) {
                return Err(ScanError::OtherFilesystem(show(path)));
            }
            names.push((name, stat.ino));
        }
        let request = ClaimRequest {
            kind: ScanKind::Refresh,
            root: &root.path,
            dev: top.dev,
            filesystem: &place.filesystem,
            replace: false,
            now_ns: self.clock.now_ns(),
        };
        let scan_id = match self.store.claim(self.host, &request)? {
            Claim::Granted { scan_id, .. } => scan_id,
            Claim::Busy { pid, started_at_ns } => {
                return Ok(Outcome::AlreadyRunning { pid, started_at_ns });
            }
        };
        let result = self
            .store
            .ensure_path(root.id, top.ino, &names)
            .and_then(|id| self.store.load_tree(path.to_vec(), id))
            .map_err(ScanError::from)
            .and_then(|forest| {
                let mut run = self.run(scan_id, &root, &top, forest, mounts);
                run.refresh()
            });
        self.release(scan_id, root.id, result)
    }

    fn top(&self, path: &[u8]) -> Result<DirStat, ScanError> {
        self.reader.stat_dir(path).map_err(|error| match error {
            ReadError::Vanished | ReadError::Stopped => ScanError::NotADirectory(show(path)),
            ReadError::OtherFilesystem => ScanError::OtherFilesystem(show(path)),
            ReadError::Denied => ScanError::Denied(show(path)),
            ReadError::Failed(error) => ScanError::Io(error),
        })
    }

    /// A failed scan gives its claim back at once; what it stored before stays.
    fn release(
        &mut self,
        scan_id: i64,
        root_id: i64,
        result: Result<ScanResult, ScanError>,
    ) -> Result<Outcome, ScanError> {
        match result {
            Ok(result) => {
                self.store.checkpoint()?;
                Ok(Outcome::Finished(result))
            }
            Err(error) => {
                // The first error is the one to report, also when the index cannot be written any more.
                let now_ns = self.clock.now_ns();
                let _ = self.store.fail(scan_id, now_ns);
                if matches!(error, ScanError::FilesystemLost(_)) {
                    let _ = self.store.mark_unavailable(root_id, now_ns);
                }
                Err(error)
            }
        }
    }

    fn scan_claimed(
        &mut self,
        scan_id: i64,
        root_id: i64,
        top: &DirStat,
    ) -> Result<ScanResult, ScanError> {
        let mounts = self.reader.mount_points()?;
        let root = self.root(root_id)?;
        let forest = self.store.load_root(&root, top.ino)?;
        let now_ns = self.clock.now_ns();
        let pass = root
            .pass
            .filter(|pass| (0..MAX_PASS_AGE_NS).contains(&(now_ns - pass.started_at_ns)))
            .unwrap_or(Pass {
                started_at_ns: now_ns,
                cursor: 0,
            });
        let percent = self.reverify_percent;
        let mut run = self.run(scan_id, &root, top, forest, mounts);
        run.pass = Some(pass);
        run.scan(percent)
    }

    fn root(&self, root_id: i64) -> Result<RootRow, ScanError> {
        self.store
            .roots()?
            .into_iter()
            .find(|root| root.id == root_id)
            .ok_or(ScanError::LostRoot)
    }

    fn run<'s>(
        &'s mut self,
        scan_id: i64,
        root: &RootRow,
        top: &DirStat,
        forest: Forest,
        mounts: HashSet<Vec<u8>>,
    ) -> Run<'s> {
        Run {
            reader: self.reader,
            clock: self.clock,
            host: self.host,
            store: &mut *self.store,
            meter: Meter::new(self.clock, self.limits),
            scan_id,
            root_id: root.id,
            root_path: root.path.clone(),
            root_ino: top.ino,
            dev: top.dev,
            forest,
            mounts,
            pass: None,
            started_ns: self.clock.now_ns(),
            changes: Changes::default(),
            pending: Vec::new(),
            flushed: self.clock.monotonic(),
            counters: Counters::default(),
        }
    }
}

struct Run<'a> {
    reader: &'a dyn TreeReader,
    clock: &'a dyn Clock,
    host: &'a dyn Host,
    store: &'a mut Store,
    meter: Meter<'a>,
    scan_id: i64,
    root_id: i64,
    root_path: Vec<u8>,
    root_ino: u64,
    dev: u64,
    forest: Forest,
    mounts: HashSet<Vec<u8>>,
    pass: Option<Pass>,
    started_ns: i64,
    changes: Changes,
    /// Found, but not listed yet, or put off by an earlier run.
    pending: Vec<Index>,
    flushed: Duration,
    counters: Counters,
}

/// Why a walk ends early.
enum Step {
    Failed(ScanError),
    /// The budget ran out: store what is there and say what is missing.
    Stop,
}

impl From<StoreError> for Step {
    fn from(error: StoreError) -> Self {
        Self::Failed(error.into())
    }
}

impl From<ScanError> for Step {
    fn from(error: ScanError) -> Self {
        Self::Failed(error)
    }
}

type Walk = Result<(), Step>;

impl Run<'_> {
    fn scan(&mut self, reverify_percent: f64) -> Result<ScanResult, ScanError> {
        self.pending = self
            .forest
            .alive()
            .filter(|(_, node)| node.state == DirState::Pending || node.deferred)
            .map(|(index, _)| index)
            .collect();
        if self.forest.node(0).id == 0 {
            self.changes.touched.push(0);
        }
        self.leave_new_mounts();
        let structure = settle(
            self.compare_known()
                .and_then(|()| self.list_pending())
                .and_then(|()| self.find_new_links()),
        )?;
        // The names are complete without the share, but the run did not do all it was asked for.
        let walked = structure && settle(self.reverify(reverify_percent))?;
        let pass = self.pass.map(|pass| {
            if structure {
                PassEnd::Done {
                    started_at_ns: pass.started_at_ns,
                }
            } else {
                PassEnd::Open(pass)
            }
        });
        self.finish(walked, pass)
    }

    /// Lists the top and then, level by level, every directory that the listings show.
    fn refresh(&mut self) -> Result<ScanResult, ScanError> {
        let walked = settle(self.list_everything())?;
        self.finish(walked, None)
    }

    /// A mount hides known directories without changing any time. Forgetting them first keeps every call away from it.
    fn leave_new_mounts(&mut self) {
        let top = self.forest.path(0);
        let hidden: Vec<Index> = self
            .mounts
            .iter()
            .filter_map(|mount| relative(&top, mount))
            .filter(|names| !names.is_empty())
            .filter_map(|names| self.forest.find(&names))
            .collect();
        for index in hidden {
            if !self.forest.node(index).removed {
                self.leave_filesystem(index);
            }
        }
    }

    /// Step 1. In inode order, because that is the order on disk; the pass can go on from any point of it.
    fn compare_known(&mut self) -> Walk {
        let cursor = self.pass.map_or(0, |pass| pass.cursor);
        let mut known: Vec<(u64, Index)> = self
            .forest
            .alive()
            .filter(|(_, node)| {
                node.state != DirState::Pending && !node.deferred && node.ino >= cursor
            })
            .map(|(index, node)| (node.ino, index))
            .collect();
        known.sort_unstable();
        for (ino, index) in known {
            if self.forest.node(index).removed {
                continue;
            }
            self.set_cursor(ino);
            self.compare(index)?;
            self.maybe_flush()?;
        }
        self.set_cursor(u64::MAX);
        Ok(())
    }

    fn set_cursor(&mut self, cursor: u64) {
        if let Some(pass) = &mut self.pass {
            pass.cursor = cursor;
        }
    }

    fn compare(&mut self, index: Index) -> Walk {
        let path = self.forest.path(index);
        let node = self.forest.node(index);
        // A mount that ends shows the directory below it without changing any time.
        let trusted =
            node.state == DirState::Listed && node.ctime_ns != 0 && node.own.mount_points == 0;
        let outside = node.state == DirState::OtherFilesystem;
        if trusted || outside {
            if !self.meter.stat() {
                return Err(Step::Stop);
            }
            self.counters.directories_checked += 1;
            match self.reader.stat_dir(&path) {
                Ok(stat) if outside && stat.dev != self.dev => return Ok(()),
                Ok(stat)
                    if trusted
                        && stat.dev == self.dev
                        && stat.ino == node.ino
                        && stat.mtime_ns == node.mtime_ns
                        && stat.ctime_ns == node.ctime_ns =>
                {
                    self.counters.directories_unchanged += 1;
                    return Ok(());
                }
                Ok(_) => {}
                Err(error) => return self.unreadable(index, &error),
            }
        }
        self.list(index)
    }

    /// Step 2. New directories bring new ones, until none is left.
    fn list_pending(&mut self) -> Walk {
        while !self.pending.is_empty() {
            let (put_off, mut batch): (Vec<Index>, Vec<Index>) = std::mem::take(&mut self.pending)
                .into_iter()
                .partition(|index| self.forest.node(*index).deferred);
            if batch.is_empty() {
                batch = put_off;
            } else {
                self.pending = put_off;
            }
            batch.sort_unstable_by_key(|index| self.forest.node(*index).ino);
            for (place, index) in batch.iter().enumerate() {
                let node = self.forest.node(*index);
                if node.removed || (node.state != DirState::Pending && !node.deferred) {
                    continue;
                }
                if let Err(step) = self.list(*index).and_then(|()| self.maybe_flush()) {
                    self.pending.extend_from_slice(&batch[place..]);
                    return Err(step);
                }
            }
        }
        Ok(())
    }

    /// A new hard link changes the directory that gets the name, not the one that already has the file. When an inode
    /// has more names than the index knows, the directory that holds it under one name is measured again.
    fn find_new_links(&mut self) -> Walk {
        self.flush()?;
        let mut names: HashMap<u64, (i64, i64)> = HashMap::new();
        for (_, link) in self.store.hard_links(&self.forest)? {
            let (found, expected) = names.entry(link.ino).or_default();
            *found += link.links_here;
            *expected = link.nlink.max(*expected);
        }
        let open: HashSet<u64> = names
            .into_iter()
            .filter(|(_, (found, expected))| found < expected)
            .map(|(ino, _)| ino)
            .collect();
        if open.is_empty() {
            return Ok(());
        }
        for index in self.store.holders(&self.forest, &open)? {
            if self.forest.node(index).removed {
                continue;
            }
            self.list(index)?;
            self.counters.directories_relinked += 1;
            self.maybe_flush()?;
        }
        Ok(())
    }

    /// Step 3. The directories measured longest ago, as many as the share allows.
    fn reverify(&mut self, percent: f64) -> Walk {
        let mut old: Vec<(i64, u64, Index)> = self
            .forest
            .alive()
            .filter(|(_, node)| {
                node.state == DirState::Listed && node.measured_at_ns < self.started_ns
            })
            .map(|(index, node)| (node.measured_at_ns, node.ino, index))
            .collect();
        old.sort_unstable();
        let known = self.forest.alive().count();
        let share = (known as f64 * percent.clamp(0.0, 100.0) / 100.0).ceil() as usize;
        old.truncate(share);
        old.sort_unstable_by_key(|(_, ino, _)| *ino);
        self.counters.reverification_planned = old.len() as u64;
        for (_, _, index) in old {
            if self.forest.node(index).removed {
                continue;
            }
            self.list(index)?;
            self.counters.directories_reverified += 1;
            self.maybe_flush()?;
        }
        // A listing can show a directory that appeared since step 2.
        self.list_pending()
    }

    fn list_everything(&mut self) -> Walk {
        let mut level = vec![0];
        while !level.is_empty() {
            level.sort_unstable_by_key(|index| self.forest.node(*index).ino);
            let mut next = Vec::new();
            for index in level {
                if self.forest.node(index).removed {
                    continue;
                }
                let path = self.forest.path(index);
                if index != 0 && self.mounts.contains(&path) {
                    self.leave_filesystem(index);
                    continue;
                }
                self.list(index)?;
                self.maybe_flush()?;
                let node = self.forest.node(index);
                if node.state == DirState::Listed && !node.removed {
                    next.extend_from_slice(&node.children);
                }
            }
            level = next;
        }
        Ok(())
    }

    /// Reads one directory and stores what it says.
    fn list(&mut self, index: Index) -> Walk {
        let path = self.forest.path(index);
        // The time before the read: whatever happens later has a later change time.
        let now_ns = self.clock.now_ns();
        let calls = self.meter.calls().total();
        let listing = match self.reader.list(&path, self.dev, &mut self.meter) {
            Ok(listing) => listing,
            Err(ReadError::Stopped) => {
                if self.meter.calls().total() > calls {
                    self.forest.node_mut(index).deferred = true;
                    self.changes.touched.push(index);
                }
                return Err(Step::Stop);
            }
            Err(error) => return self.unreadable(index, &error),
        };
        self.counters.directories_listed += 1;
        self.counters.vanished += listing.vanished;
        let mounts = &self.mounts;
        let applied = self.forest.apply(index, &listing, now_ns, |name| {
            mounts.contains(&join(&path, name))
        });
        self.changes.touched.push(index);
        self.changes.touched.extend(&applied.renamed);
        self.changes.touched.extend(&applied.new_directories);
        self.changes.rows.push((index, applied.rows));
        self.pending.extend(applied.new_directories);
        Ok(())
    }

    fn unreadable(&mut self, index: Index, error: &ReadError) -> Walk {
        let state = match error {
            // The top of a refresh can go away alone. When the root is gone too, that is the error.
            ReadError::Vanished if index == 0 => {
                self.check_place()?;
                return Err(ScanError::NotADirectory(show(&self.forest.path(0))).into());
            }
            ReadError::Vanished => {
                self.counters.vanished += 1;
                self.leave_filesystem(index);
                return Ok(());
            }
            ReadError::OtherFilesystem if index == 0 => {
                self.check_place()?;
                return Err(ScanError::OtherFilesystem(show(&self.forest.path(0))).into());
            }
            ReadError::OtherFilesystem => {
                self.forest.mark_boundary(index, self.clock.now_ns());
                self.changes.touched.push(index);
                self.changes.rows.push((index, FileRows::default()));
                return Ok(());
            }
            ReadError::Stopped => return Err(Step::Stop),
            ReadError::Denied => DirState::Denied,
            ReadError::Failed(_) => DirState::Failed,
        };
        let node = self.forest.node_mut(index);
        node.state = state;
        node.deferred = false;
        self.changes.touched.push(index);
        Ok(())
    }

    /// The directory is not part of this filesystem (any more).
    fn leave_filesystem(&mut self, index: Index) {
        if let Some(parent) = self.forest.detach(index) {
            self.changes.touched.push(parent);
        }
    }

    fn maybe_flush(&mut self) -> Walk {
        let due = self.clock.monotonic().saturating_sub(self.flushed) >= FLUSH_EVERY
            || self.changes.touched.len() >= FLUSH_DIRECTORIES;
        if due {
            self.flush()?;
        }
        Ok(())
    }

    /// Everything read since the last call came from the indexed filesystem only if the root is still there now.
    fn check_place(&self) -> Result<(), ScanError> {
        match self.reader.stat_dir(&self.root_path) {
            Ok(top) if top.dev == self.dev && top.ino == self.root_ino => Ok(()),
            _ => Err(ScanError::FilesystemLost(show(&self.root_path))),
        }
    }

    fn flush(&mut self) -> Result<(), ScanError> {
        self.check_place()?;
        self.store.flush(
            self.scan_id,
            self.root_id,
            &mut self.forest,
            &mut self.changes,
            self.pass,
            self.clock.now_ns(),
        )?;
        self.flushed = self.clock.monotonic();
        Ok(())
    }

    fn finish(&mut self, walked: bool, pass: Option<PassEnd>) -> Result<ScanResult, ScanError> {
        self.flush()?;
        let mut links = self.store.hard_links(&self.forest)?;
        let hints = self.store.hints(&self.forest)?;
        let sums = roll_up(&self.forest, &mut links, &hints);
        let unvisited = match self.pass {
            Some(pass) if !walked => self
                .forest
                .alive()
                .filter(|(_, node)| {
                    node.state == DirState::Pending || node.deferred || node.ino >= pass.cursor
                })
                .count(),
            Some(_) => 0,
            None => self
                .forest
                .alive()
                .filter(|(_, node)| node.measured_at_ns < self.started_ns)
                .count(),
        } as u64;
        let complete = walked && sums[0].missing == 0 && sums[0].unreadable == 0;
        let Calls { stats, listings } = self.meter.calls();
        self.counters.stat_calls = stats;
        self.counters.listing_calls = listings;
        self.counters.elapsed_ms = u64::try_from(self.meter.elapsed().as_millis()).unwrap_or(0);
        self.counters.disk_read_bytes = self.host.bytes_read();
        self.store.finish(
            &self.forest,
            &sums,
            &Finish {
                scan_id: self.scan_id,
                root_id: self.root_id,
                state: if complete {
                    ScanState::Complete
                } else {
                    ScanState::Partial
                },
                now_ns: self.clock.now_ns(),
                report: &serde_json::to_string(&self.counters)?,
                pass,
            },
        )?;
        Ok(ScanResult {
            complete,
            stopped: self.meter.stopped(),
            unvisited,
            counters: self.counters.clone(),
        })
    }
}

/// `true` when the walk reached its end, `false` when the budget stopped it.
fn settle(walk: Walk) -> Result<bool, ScanError> {
    match walk {
        Ok(()) => Ok(true),
        Err(Step::Stop) => Ok(false),
        Err(Step::Failed(error)) => Err(error),
    }
}
