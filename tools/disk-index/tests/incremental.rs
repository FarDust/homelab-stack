//! A second scan sees exactly what a first one would, at the cost of one stat call per unchanged directory.
#![cfg(target_os = "linux")]

mod support;

use std::ffi::OsStr;
use std::fs::{self, File, FileTimes};
use std::os::unix::ffi::OsStrExt;
use std::os::unix::fs::{MetadataExt, PermissionsExt, symlink};
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, SystemTime};

use disk_index::adapters::platform::LocalTree;
use disk_index::application::budget::Limits;
use disk_index::contract::{ListingState, StalenessKind, Status};
use support::{Fixture, du};

fn sample() -> Fixture {
    let space = Fixture::new();
    space.file("a/one", 5000);
    space.file("a/deep/two", 9000);
    space.file("b/three", 100);
    space.dir("empty");
    space
}

#[test]
fn an_unchanged_tree_costs_one_stat_call_per_directory() {
    let space = sample();
    let first = space.scan();
    assert!(first.complete);
    assert_eq!(first.counters.directories_listed, 5);
    let second = space.scan();
    assert!(second.complete);
    assert_eq!(second.counters.directories_unchanged, 5);
    assert_eq!(
        (second.counters.stat_calls, second.counters.listing_calls),
        (5, 0)
    );
    let sums = space.sums(&space.root());
    assert_eq!(sums.allocated_bytes, du(&space.root()));
    assert_eq!((sums.files, sums.directories, sums.entries), (3, 4, 7));
    assert_eq!(sums.apparent_bytes, 14_100);
}

#[test]
fn added_deleted_and_renamed_entries_are_seen() {
    let space = sample();
    space.scan();
    space.file("a/deep/added/four", 20_000);
    fs::remove_dir_all(space.path("b")).unwrap();
    fs::rename(space.path("empty"), space.path("renamed")).unwrap();
    let scan = space.scan();
    // The root, `deep`, `added` and, because a rename changes its change time, `renamed`.
    assert_eq!(scan.counters.directories_listed, 4);
    assert_eq!(space.everything(), space.everything_from_scratch());
    assert_eq!(space.sums(&space.root()).allocated_bytes, du(&space.root()));
}

#[test]
fn a_replaced_directory_is_not_mistaken_for_the_old_one() {
    let space = sample();
    space.scan();
    fs::remove_dir_all(space.path("a")).unwrap();
    space.file("a/deep/other", 40_000);
    space.scan();
    assert_eq!(space.everything(), space.everything_from_scratch());
}

#[test]
fn names_that_were_swapped_keep_their_own_facts() {
    let space = sample();
    space.scan();
    fs::rename(space.path("a"), space.path("tmp")).unwrap();
    fs::rename(space.path("b"), space.path("a")).unwrap();
    fs::rename(space.path("tmp"), space.path("b")).unwrap();
    space.scan();
    assert_eq!(space.everything(), space.everything_from_scratch());
}

#[test]
fn growth_in_place_is_stale_until_it_is_measured_again_and_the_answer_says_so() {
    let space = sample();
    space.scan();
    let before = space.sums(&space.root()).allocated_bytes;
    fs::write(space.path("a/one"), vec![1; 400_000]).unwrap();
    let scan = space.scan();
    assert_eq!(scan.counters.directories_listed, 0);
    let tree = space.tree(&space.root());
    assert_eq!(tree.sums.unwrap().allocated_bytes, before);
    assert_eq!(
        tree.staleness.kind,
        StalenessKind::FileFactsOlderThanStructure
    );
    assert!(tree.staleness.files_measured_since <= tree.staleness.structure_as_of);

    let scan = space.refresh(&space.path("a"));
    assert!(scan.complete);
    assert_eq!(scan.counters.directories_listed, 2);
    let tree = space.tree(&space.path("a"));
    assert_eq!(tree.sums.unwrap().allocated_bytes, du(&space.path("a")));
    assert_eq!(tree.staleness.kind, StalenessKind::SinceLastScan);

    space.scan();
    assert_eq!(space.sums(&space.root()).allocated_bytes, du(&space.root()));
}

#[test]
fn a_share_of_the_unchanged_directories_is_measured_again_oldest_first() {
    let space = sample();
    space.scan();
    fs::write(space.path("a/one"), vec![1; 400_000]).unwrap();
    // 5 directories at 40 percent: 2 per run, so 3 runs cover all.
    for _ in 0..3 {
        let scan = space.run(&LocalTree, Limits::default(), 40.0, None);
        assert_eq!(scan.counters.directories_reverified, 2);
        assert_eq!(scan.counters.reverification_planned, 2);
    }
    assert_eq!(space.sums(&space.root()).allocated_bytes, du(&space.root()));
}

#[test]
fn a_directory_that_just_changed_is_listed_again() {
    let space = sample();
    // With the real clock every directory of the sample is younger than two seconds.
    let mut store = disk_index::adapters::store::Store::open(&space.db()).unwrap();
    let mut scanner = disk_index::application::scan::Scanner {
        reader: &LocalTree,
        clock: &space.clock.0,
        host: &disk_index::adapters::platform::LocalHost,
        store: &mut store,
        limits: Limits::default(),
        reverify_percent: 0.0,
        accept_new_filesystem: false,
    };
    let root = space.root();
    scanner.scan(root.as_os_str().as_bytes()).unwrap();
    drop(store);
    assert_eq!(space.tree(&root).ctime_ns, None);
    assert_eq!(space.scan().counters.directories_listed, 5);
    assert_eq!(space.scan().counters.directories_listed, 0);
}

#[test]
fn hard_links_count_once_and_only_free_space_with_their_last_name() {
    let space = Fixture::new();
    let file = space.file("a/x/file", 100_000);
    space.dir("a/y");
    space.dir("b");
    fs::hard_link(&file, space.path("a/x/second")).unwrap();
    fs::hard_link(&file, space.path("a/y/third")).unwrap();
    space.scan();
    let blocks = i64::try_from(fs::metadata(&file).unwrap().blocks()).unwrap() * 512;
    for path in ["", "a", "a/x", "a/y", "b"] {
        let path = space.path(path);
        assert_eq!(space.sums(&path).allocated_bytes, du(&path), "{path:?}");
    }
    let sums = space.sums(&space.path("a"));
    assert_eq!(sums.reclaimable_bytes, Some(sums.allocated_bytes));
    assert_eq!((sums.files, sums.apparent_bytes), (3, 100_000));
    let part = space.sums(&space.path("a/x"));
    assert_eq!(
        part.allocated_bytes - part.reclaimable_bytes.unwrap(),
        blocks
    );

    // A new name elsewhere changes only the directory that got it, and the old ones by their link count.
    fs::hard_link(&file, space.path("b/fourth")).unwrap();
    space.scan();
    for path in ["", "a", "b"] {
        let path = space.path(path);
        assert_eq!(space.sums(&path).allocated_bytes, du(&path), "{path:?}");
    }
}

#[test]
fn a_second_name_elsewhere_is_counted_once_although_the_first_directory_did_not_change() {
    let space = Fixture::new();
    let file = space.file("cache/file", 100_000);
    space.dir("project");
    space.scan();
    fs::hard_link(&file, space.path("project/file")).unwrap();
    let scan = space.scan();
    assert_eq!(scan.counters.directories_relinked, 1);
    assert_eq!(space.sums(&space.root()).allocated_bytes, du(&space.root()));
    let cache = space.sums(&space.path("cache"));
    assert!(cache.allocated_bytes - cache.reclaimable_bytes.unwrap() >= 100_000);
    assert_eq!(space.scan().counters.directories_relinked, 0);
}

#[test]
fn a_sparse_file_counts_its_blocks() {
    let space = Fixture::new();
    let file = File::create(space.path("sparse")).unwrap();
    file.set_len(200 * 1024 * 1024).unwrap();
    space.scan();
    let (_, answer) = space.query(&space.root(), 0);
    let sums = answer.trees[0].sums.clone().unwrap();
    assert_eq!(sums.apparent_bytes, 200 * 1024 * 1024);
    assert_eq!(sums.allocated_bytes, du(&space.root()));
    assert!(sums.allocated_bytes < 1024 * 1024);
    assert!(answer.large_files.is_empty());
}

#[test]
fn a_large_file_has_its_own_row_and_loses_it_with_its_directory() {
    let space = Fixture::new();
    let file = space.file("big/image", 65 * 1024 * 1024);
    space.scan();
    let (_, answer) = space.query(&space.root(), 0);
    assert_eq!(answer.large_files.len(), 1);
    let row = &answer.large_files[0];
    assert_eq!(row.path.text.as_deref(), file.to_str());
    assert_eq!(row.size_bytes, 65 * 1024 * 1024);
    fs::remove_dir_all(space.path("big")).unwrap();
    space.scan();
    assert!(space.query(&space.root(), 0).1.large_files.is_empty());
}

#[test]
fn a_directory_without_permission_makes_the_answer_partial_until_it_opens() {
    let space = sample();
    let closed = space.path("a/deep");
    fs::set_permissions(&closed, fs::Permissions::from_mode(0o000)).unwrap();
    assert!(
        fs::read_dir(&closed).is_err(),
        "run the tests as an ordinary user"
    );
    let scan = space.scan();
    assert!(!scan.complete);
    let (status, answer) = space.query(&space.root(), 0);
    assert_eq!(status, Status::Partial);
    assert_eq!(answer.trees[0].missing_directories, 1);
    assert_eq!(answer.trees[0].sums.as_ref().unwrap().single_owner, None);
    assert_eq!(space.tree(&closed).listing, ListingState::Denied);
    // What does not hold the closed directory is complete.
    assert_eq!(space.query(&space.path("b"), 0).0, Status::Complete);
    fs::set_permissions(&closed, fs::Permissions::from_mode(0o755)).unwrap();
    assert!(space.scan().complete);
    assert_eq!(space.everything(), space.everything_from_scratch());
}

#[test]
fn symbolic_links_are_counted_but_never_followed() {
    let space = Fixture::new();
    space.file("target/file", 50_000);
    symlink(space.path("target"), space.path("to_directory")).unwrap();
    symlink(space.path("target/file"), space.path("to_file")).unwrap();
    symlink("/nowhere", space.path("broken")).unwrap();
    symlink(space.root(), space.path("target/loop")).unwrap();
    space.scan();
    let sums = space.sums(&space.root());
    assert_eq!((sums.files, sums.directories), (5, 1));
    assert_eq!(sums.allocated_bytes, du(&space.root()));
    assert_eq!(sums.apparent_bytes, 50_000);
}

#[test]
fn a_link_in_the_path_of_a_root_is_refused() {
    use disk_index::application::ports::{ReadError, TreeReader};
    let space = sample();
    symlink(space.path("a"), space.path("link")).unwrap();
    let mut meter = disk_index::application::budget::Meter::new(&space.clock, Limits::default());
    let below = space.path("link/deep");
    let read = LocalTree.list(below.as_os_str().as_bytes(), 0, &mut meter);
    assert!(matches!(read, Err(ReadError::Vanished)));
}

#[test]
fn names_that_are_not_utf8_survive() {
    let space = Fixture::new();
    let name = OsStr::from_bytes(b"caf\xe9 \xff\n");
    let odd = space.root().join(name);
    fs::create_dir(&odd).unwrap();
    fs::write(odd.join(name), b"x").unwrap();
    space.scan();
    let tree = space.tree(&odd);
    assert_eq!(tree.path.text, None);
    let decoded = disk_index::contract::PathName::decode(&tree.path.base64).unwrap();
    assert_eq!(decoded, odd.as_os_str().as_bytes());
    assert_eq!(tree.sums.unwrap().files, 1);
}

#[test]
fn owner_and_read_times_describe_the_whole_tree() {
    let space = Fixture::new();
    let old = SystemTime::now() - Duration::from_secs(90 * 86_400);
    let read = SystemTime::now() - Duration::from_secs(40 * 86_400);
    let git_read = SystemTime::now() - Duration::from_secs(86_400);
    for (name, accessed) in [("repo/src/main", read), ("repo/.git/index", git_read)] {
        let file = File::create(space.file(name, 10)).unwrap();
        file.set_times(FileTimes::new().set_accessed(accessed).set_modified(old))
            .unwrap();
    }
    space.scan();
    let seconds = |time: SystemTime| {
        let since = time.duration_since(SystemTime::UNIX_EPOCH).unwrap();
        Some(i64::try_from(since.as_secs()).unwrap())
    };
    let sums = space.sums(&space.path("repo"));
    assert_eq!(sums.newest_atime, seconds(git_read));
    assert_eq!(sums.newest_atime_outside_git, seconds(read));
    assert_eq!(sums.single_owner, Some(true));
    assert_eq!(
        space.tree(&space.path("repo")).owner_uid,
        Some(fs::metadata(space.root()).unwrap().uid())
    );
    // `/etc` or any other tree with two owners is not at hand here; `Owner::merge` has its own test.
}

#[test]
fn a_scan_beside_a_busy_writer_ends_without_an_error() {
    let space = Fixture::new();
    for n in 0..200 {
        space.file(&format!("d{n}/keep"), 10);
    }
    let stop = AtomicBool::new(false);
    std::thread::scope(|scope| {
        scope.spawn(|| {
            let mut n = 0;
            while !stop.load(Ordering::Relaxed) {
                n = (n + 7) % 200;
                let _ = fs::remove_dir_all(space.path(&format!("d{n}")));
                space.file(&format!("d{n}/keep"), 10);
                space.file(&format!("d{n}/more/file"), 10);
            }
        });
        for _ in 0..5 {
            space.scan();
        }
        stop.store(true, Ordering::Relaxed);
    });
    let scan = space.scan();
    assert!(scan.complete);
    assert_eq!(space.everything(), space.everything_from_scratch());
}

/// Many small random changes, compared with an index that starts empty after every round.
#[test]
fn random_changes_give_the_same_index_as_a_first_scan() {
    let space = Fixture::new();
    let mut state: u64 = 20_261_229;
    let mut random = |limit: u64| {
        // Knuth's MMIX generator: the same sequence on every run.
        state = state
            .wrapping_mul(6_364_136_223_846_793_005)
            .wrapping_add(1_442_695_040_888_963_407);
        (state >> 33) % limit
    };
    let place = |random: &mut dyn FnMut(u64) -> u64| {
        let depth = 1 + random(3);
        (0..depth)
            .map(|_| format!("d{}", random(4)))
            .collect::<Vec<_>>()
            .join("/")
    };
    for round in 0..40 {
        for _ in 0..8 {
            let one = place(&mut random);
            let two = place(&mut random);
            let name = random(5);
            // Every change may hit a path that does not fit; then nothing happens, which is a change as good as any.
            match random(6) {
                0 | 1 => {
                    let bytes = usize::try_from(random(30_000)).unwrap();
                    fs::create_dir_all(space.path(&one)).unwrap();
                    let _ = fs::remove_file(space.path(&format!("{one}/f{name}")));
                    space.file(&format!("{one}/f{name}"), bytes);
                }
                2 => drop(fs::remove_dir_all(space.path(&one))),
                3 => drop(fs::rename(space.path(&one), space.path(&two))),
                4 => drop(fs::hard_link(
                    space.path(&format!("{one}/f{name}")),
                    space.path(&format!("{two}/f{}", random(5))),
                )),
                _ => drop(fs::remove_file(space.path(&format!("{one}/f{name}")))),
            }
        }
        assert!(space.scan().complete);
        let allocated = space.sums(&space.root()).allocated_bytes;
        assert_eq!(allocated, du(&space.root()), "round {round}");
    }
    space.run(&LocalTree, Limits::default(), 100.0, None);
    assert_eq!(space.everything(), space.everything_from_scratch());
}
