//! Where a root ends, and what happens when its disk is not there.
#![cfg(target_os = "linux")]

mod support;

use std::cell::Cell;
use std::path::Path;

use disk_index::adapters::platform::LocalTree;
use disk_index::application::budget::Limits;
use disk_index::application::scan::{ScanError, ScanResult};
use disk_index::contract::{ListingState, ProtectionState, StalenessKind, Status};
use disk_index::domain::filesystem::Filesystem;
use support::{Altered, Fixture};

fn sample() -> Fixture {
    let space = Fixture::new();
    space.file("holder/own", 5000);
    space.file("holder/inside/deep/file", 9000);
    space.file("beside/file", 100);
    space
}

fn attempt(space: &Fixture, reader: &Altered, accept: bool) -> Result<ScanResult, ScanError> {
    space.attempt(reader, Limits::default(), 0.0, None, accept)
}

#[test]
fn a_filesystem_that_no_mount_names_makes_the_answer_partial_and_is_named() {
    let space = sample();
    let inside = space.path("holder/inside");
    let mut reader = Altered::new();
    reader.foreign = Some(inside.clone());
    for _ in 0..2 {
        assert!(!attempt(&space, &reader, false).unwrap().complete);
        for path in [space.root(), space.path("holder")] {
            let (status, answer) = space.query(&path, 0);
            assert_eq!(status, Status::Partial);
            let names: Vec<_> = answer
                .skipped_filesystems
                .iter()
                .map(|path| path.text.as_deref())
                .collect();
            assert_eq!(names, [inside.to_str()]);
            let tree = &answer.trees[0];
            assert_eq!(tree.missing_directories, 1);
            assert_eq!(tree.protection.state, ProtectionState::Unknown);
            assert_eq!(tree.sums.as_ref().unwrap().reclaimable_bytes, None);
        }
        assert_eq!(space.tree(&inside).listing, ListingState::OtherFilesystem);
        let (status, answer) = space.query(&space.path("beside"), 0);
        assert_eq!(status, Status::Complete);
        assert!(answer.skipped_filesystems.is_empty());
    }
    // Later it is an ordinary directory again.
    assert!(space.scan().complete);
    assert_eq!(space.everything(), space.everything_from_scratch());
    // And the other way: what was known below it goes, and the answer says that something is missing.
    space.run(&reader, Limits::default(), 100.0, None);
    assert_eq!(space.query(&space.root(), 0).0, Status::Partial);
    assert_eq!(space.sums(&space.root()).files, 2);
}

fn place(uuid: &str, mount_point: &Path) -> Filesystem {
    Filesystem {
        kind: "ext4".to_owned(),
        uuid: Some(uuid.to_owned()),
        source: b"/dev/disk".to_vec(),
        mount_point: mount_point.to_str().unwrap().into(),
        mounted_tree: b"/".to_vec(),
    }
}

fn assert_kept_and_stale(space: &Fixture) {
    for path in [space.root(), space.path("holder/inside")] {
        let (status, answer) = space.query(&path, 0);
        assert_eq!(status, Status::Stale);
        let tree = &answer.trees[0];
        assert_eq!(tree.staleness.kind, StalenessKind::RootUnavailable);
        assert!(tree.staleness.unavailable_since.is_some());
    }
    assert_eq!(space.sums(&space.root()).files, 3);
}

#[test]
fn a_disk_that_is_not_mounted_leaves_its_index_as_it_was() {
    let space = sample();
    let reader = Altered::new();
    reader.place.replace(Some(place("a", &space.root())));
    assert!(attempt(&space, &reader, false).unwrap().complete);

    // The directory below the mount point is empty and lies on the disk above.
    std::fs::rename(space.root(), space.root().with_extension("disk")).unwrap();
    std::fs::create_dir(space.root()).unwrap();
    reader.place.replace(Some(place("b", Path::new("/"))));
    let error = attempt(&space, &reader, false).unwrap_err();
    assert!(matches!(error, ScanError::FilesystemChanged { .. }));
    let text = error.to_string();
    assert!(
        text.contains("UUID a") && text.contains("UUID b"),
        "it names both: {text}"
    );
    assert_kept_and_stale(&space);
    let refresh = space.attempt(&reader, Limits::default(), 0.0, Some(&space.root()), false);
    assert!(matches!(refresh, Err(ScanError::FilesystemChanged { .. })));
    assert_kept_and_stale(&space);

    // Without even the mount point.
    std::fs::remove_dir(space.root()).unwrap();
    assert!(attempt(&space, &reader, false).is_err());
    assert_kept_and_stale(&space);

    // The disk is back, under any device name.
    std::fs::rename(space.root().with_extension("disk"), space.root()).unwrap();
    let mut back = place("a", &space.root());
    back.source = b"/dev/other".to_vec();
    reader.place.replace(Some(back));
    let scan = attempt(&space, &reader, false).unwrap();
    assert!(scan.complete);
    assert_eq!(space.query(&space.root(), 0).0, Status::Complete);
    assert_eq!(space.sums(&space.root()).files, 3);
}

#[test]
fn another_disk_replaces_the_index_only_when_the_caller_accepts_it() {
    let space = sample();
    let reader = Altered::new();
    reader.place.replace(Some(place("a", &space.root())));
    attempt(&space, &reader, false).unwrap();
    reader.place.replace(Some(place("b", &space.root())));
    assert!(attempt(&space, &reader, false).is_err());
    let scan = attempt(&space, &reader, true).unwrap();
    assert!(scan.complete);
    // Nothing is taken over from the other disk, although the times are equal here.
    assert_eq!(scan.counters.directories_unchanged, 0);
    assert_eq!(space.query(&space.root(), 0).0, Status::Complete);
    assert_eq!(space.everything(), space.everything_from_scratch());
}

#[test]
fn a_disk_that_goes_away_during_a_scan_erases_nothing() {
    let space = sample();
    space.scan();
    let before = space.everything();
    // One change makes the scan read; then the disk is gone.
    for listings in 1..5 {
        let mut reader = Altered::new();
        reader.unmounts_after = Some((space.root(), Cell::new(listings)));
        let result = space.attempt(&reader, Limits::default(), 100.0, None, false);
        assert!(
            matches!(result, Err(ScanError::FilesystemLost(_))),
            "after {listings} listings: {result:?}"
        );
        assert_kept_and_stale(&space);
        assert_eq!(space.everything(), before);
    }
    assert!(space.run(&LocalTree, Limits::default(), 0.0, None).complete);
    assert_eq!(space.query(&space.root(), 0).0, Status::Complete);
}
