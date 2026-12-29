//! Budgets, boundaries, interruptions and the one-scan-per-disk rule.
#![cfg(target_os = "linux")]

mod support;

use std::cell::Cell;
use std::io;
use std::os::unix::ffi::OsStrExt;
use std::path::Path;

use disk_index::adapters::platform::{LocalHost, LocalTree};
use disk_index::adapters::store::{Claim, ClaimRequest, ScanKind, Store};
use disk_index::application::budget::{Limits, StopReason};
use disk_index::application::ports::{Clock, Host, ProcessId, TreeReader};
use disk_index::application::scan::{Outcome, Scanner};
use disk_index::contract::{StalenessKind, Status};
use support::{Altered, Fixture, du};

fn calls(limit: u64) -> Limits {
    Limits {
        calls: Some(limit),
        ..Limits::default()
    }
}

fn wide() -> Fixture {
    let space = Fixture::new();
    for n in 0..30 {
        space.file(&format!("d{n}/sub/file"), 3000);
    }
    space
}

#[test]
fn a_budget_gives_a_partial_result_and_the_next_runs_finish_it() {
    let space = wide();
    let first = space.run(&LocalTree, calls(20), 0.0, None);
    assert!(!first.complete);
    assert_eq!(first.stopped, Some(StopReason::CallBudget));
    assert!(first.unvisited > 0);
    let (status, answer) = space.query(&space.root(), 0);
    assert_eq!(status, Status::Partial);
    assert!(answer.trees[0].missing_directories > 0);

    let mut listed = first.counters.directories_listed;
    let mut runs = 1;
    loop {
        let run = space.run(&LocalTree, calls(20), 0.0, None);
        assert!(run.counters.stat_calls + run.counters.listing_calls <= 20);
        listed += run.counters.directories_listed;
        runs += 1;
        if run.complete {
            break;
        }
        assert!(runs < 20, "every run gets further");
    }
    // 61 directories, each listed once over all runs.
    assert_eq!(listed, 61);
    assert_eq!(space.everything(), space.everything_from_scratch());
}

#[test]
fn an_interrupted_comparison_goes_on_where_it_stopped() {
    let space = wide();
    space.scan();
    let as_of = space.tree(&space.root()).staleness.structure_as_of;
    let mut checked = 0;
    let mut runs = 0;
    loop {
        let run = space.run(&LocalTree, calls(25), 0.0, None);
        checked += run.counters.directories_checked;
        runs += 1;
        if run.complete {
            break;
        }
        assert_eq!(run.stopped, Some(StopReason::CallBudget));
        // The tree is known in full, and the answer keeps the time of the last finished comparison.
        assert_eq!(space.tree(&space.root()).staleness.structure_as_of, as_of);
    }
    assert_eq!((runs, checked), (3, 61));
}

#[test]
fn a_refresh_that_runs_out_of_budget_is_partial() {
    let space = wide();
    space.scan();
    let refresh = space.run(&LocalTree, calls(10), 0.0, Some(&space.root()));
    assert!(!refresh.complete);
    assert!(refresh.unvisited > 0);
}

#[test]
fn a_directory_too_large_for_one_run_does_not_keep_the_others_waiting() {
    let space = Fixture::new();
    // Made first, so that it has the lowest inode and is first in line.
    space.dir("huge");
    for n in 0..200 {
        space.file(&format!("huge/f{n}"), 10);
    }
    for n in 0..30 {
        space.file(&format!("d{n}/sub/file"), 3000);
    }
    for _ in 0..12 {
        assert!(!space.run(&LocalTree, calls(60), 0.0, None).complete);
    }
    for n in 0..30 {
        let (status, _) = space.query(&space.path(&format!("d{n}")), 0);
        assert_eq!(status, Status::Complete, "d{n}");
    }
    assert_eq!(space.query(&space.path("huge"), 0).0, Status::Partial);
    assert!(space.scan().complete);
    assert_eq!(space.everything(), space.everything_from_scratch());

    // The same for a known directory that changed.
    space.file("huge/new", 10);
    space.file("d9/new/file", 10);
    for _ in 0..6 {
        assert!(!space.run(&LocalTree, calls(90), 0.0, None).complete);
    }
    assert_eq!(space.sums(&space.path("d9")).files, 2);
    assert!(space.scan().complete);
    assert_eq!(space.everything(), space.everything_from_scratch());
}

#[test]
fn a_budget_that_ends_during_the_share_makes_the_run_partial() {
    let space = wide();
    space.scan();
    let run = space.run(&LocalTree, calls(65), 100.0, None);
    assert_eq!(run.stopped, Some(StopReason::CallBudget));
    assert!(!run.complete);
    // The names were compared in full all the same.
    assert_eq!(space.query(&space.root(), 0).0, Status::Complete);
}

#[test]
fn a_replaced_directory_has_no_old_sums_after_a_refresh_that_died() {
    let space = wide();
    space.scan();
    let path = space.path("d5");
    std::fs::rename(&path, space.path("old")).unwrap();
    space.file("d5/new", 10);
    let mut reader = Altered::new();
    reader.fails_after = Some(Cell::new(0));
    let died = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
        space.run(&reader, Limits::default(), 0.0, Some(&path))
    }));
    assert!(died.is_err());
    let (status, answer) = space.query(&path, 0);
    assert_eq!(status, Status::Partial);
    assert_eq!(answer.trees[0].sums, None);
}

#[test]
fn a_refresh_finds_a_tree_the_index_does_not_know_yet() {
    let space = wide();
    space.scan();
    space.file("new/inner/file", 70_000);
    let path = space.path("new/inner");
    let refresh = space.refresh(&path);
    assert!(refresh.complete);
    assert_eq!(space.sums(&path).allocated_bytes, du(&path));
    space.scan();
    assert_eq!(space.everything(), space.everything_from_scratch());
}

#[test]
fn a_directory_that_disappears_before_its_listing_is_left_out() {
    let space = wide();
    let mut reader = Altered::new();
    reader.vanishes = Some(space.path("d7/sub"));
    let scan = space.run(&reader, Limits::default(), 0.0, None);
    assert_eq!(scan.counters.vanished, 1);
    assert!(scan.complete);
    assert_eq!(space.everything(), space.everything_from_scratch());
}

#[test]
fn another_filesystem_is_counted_but_not_entered_and_comes_back_after_unmounting() {
    let space = wide();
    let mut reader = Altered::new();
    reader.mounts = vec![space.path("d3")];
    let scan = space.run(&reader, Limits::default(), 0.0, None);
    assert!(scan.complete);
    let sums = space.sums(&space.root());
    assert_eq!((sums.mount_points, sums.directories), (1, 58));
    // No time changes when a mount ends.
    space.scan();
    assert_eq!(space.everything(), space.everything_from_scratch());
    // Nor when one begins.
    space.run(&reader, Limits::default(), 0.0, None);
    space.run(&reader, Limits::default(), 0.0, None);
    assert_eq!(space.sums(&space.root()).mount_points, 1);
    assert_eq!(space.sums(&space.root()).directories, 58);
}

#[test]
fn real_mounts_below_dev_are_not_entered() {
    let space = Fixture::new();
    let mut store = Store::open(&space.db()).unwrap();
    let mounted = LocalTree
        .mount_points()
        .unwrap()
        .iter()
        .filter(|path| path.starts_with(b"/dev/"))
        .count();
    assert!(mounted > 0, "Linux mounts /dev/pts or /dev/shm");
    let mut scanner = Scanner {
        reader: &LocalTree,
        clock: &space.clock,
        host: &LocalHost,
        store: &mut store,
        limits: Limits::default(),
        reverify_percent: 0.0,
        accept_new_filesystem: false,
    };
    scanner.scan(b"/dev").unwrap();
    drop(store);
    let (_, answer) = space.query(Path::new("/dev"), 1);
    let sums = answer.trees[0].sums.as_ref().unwrap();
    assert!(sums.mount_points > 0);
    let names: Vec<_> = answer.trees.iter().map(|t| t.path.text.clone()).collect();
    assert!(!names.contains(&Some("/dev/pts".to_owned())));
}

#[test]
fn a_scan_that_dies_leaves_an_index_that_answers_and_goes_on() {
    let space = wide();
    space.scan();
    for n in 0..30 {
        space.file(&format!("d{n}/later/file"), 3000);
    }
    let mut reader = Altered::new();
    reader.fails_after = Some(Cell::new(20));
    let died = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
        space.run(&reader, Limits::default(), 0.0, None)
    }));
    assert!(died.is_err());
    // The old sums are still there, together.
    let sums = space.sums(&space.root());
    assert_eq!(sums.files, 30);
    // The claim of this process is still a running one, so the next scan must come from a "later" process.
    let outcome = scan_as(&space, &OtherHost { alive: false });
    assert!(matches!(outcome, Outcome::Finished(result) if result.complete));
    assert_eq!(space.everything(), space.everything_from_scratch());
}

struct OtherHost {
    alive: bool,
}

impl Host for OtherHost {
    fn name(&self) -> io::Result<String> {
        Ok("test".to_owned())
    }
    fn this_process(&self) -> io::Result<ProcessId> {
        Ok(ProcessId {
            boot_id: "boot".to_owned(),
            pid: 1,
            started: 1,
        })
    }
    fn is_running(&self, _process: &ProcessId) -> bool {
        self.alive
    }
    fn disks(&self, dev: u64) -> Vec<String> {
        LocalHost.disks(dev)
    }
    fn bytes_read(&self) -> Option<u64> {
        None
    }
}

fn scan_as(space: &Fixture, host: &dyn Host) -> Outcome {
    let mut store = Store::open(&space.db()).unwrap();
    let mut scanner = Scanner {
        reader: &LocalTree,
        clock: &space.clock,
        host,
        store: &mut store,
        limits: Limits::default(),
        reverify_percent: 0.0,
        accept_new_filesystem: false,
    };
    let root = space.root();
    scanner.scan(root.as_os_str().as_bytes()).unwrap()
}

#[test]
fn a_second_scan_of_the_same_disk_is_told_so_at_once() {
    let space = wide();
    space.scan();
    let mut store = Store::open(&space.db()).unwrap();
    let dev = LocalTree
        .stat_dir(space.root().as_os_str().as_bytes())
        .unwrap()
        .dev;
    let request = ClaimRequest {
        kind: ScanKind::Scan,
        root: b"/some/other/root",
        dev,
        filesystem: &LocalTree.filesystem(b"/", dev).unwrap(),
        replace: false,
        now_ns: space.clock.now_ns(),
    };
    let claim = store.claim(&LocalHost, &request).unwrap();
    assert!(matches!(claim, Claim::Granted { .. }));
    let outcome = scan_as(&space, &OtherHost { alive: true });
    assert!(matches!(outcome, Outcome::AlreadyRunning { .. }));
    // Readers do not care.
    assert_eq!(space.query(&space.root(), 0).0, Status::Complete);
    // A dead owner does not keep the disk.
    let outcome = scan_as(&space, &OtherHost { alive: false });
    assert!(matches!(outcome, Outcome::Finished(_)));
}

#[test]
fn a_tree_that_was_never_listed_says_so() {
    let space = wide();
    space.run(&LocalTree, calls(1), 0.0, None);
    let tree = space.tree(&space.path("d1"));
    assert!(!tree.complete);
    assert_eq!(tree.staleness.kind, StalenessKind::Unknown);
}
