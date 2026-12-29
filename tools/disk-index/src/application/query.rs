//! Answers from the index alone: no filesystem call.

use super::ports::Host;
use super::scan::{Counters, ScanError, ScanResult};
use crate::adapters::store::{DirectoryRow, Listed, RootRow, Store, StoreError};
use crate::contract::{
    ExportAnswer, LargeFile, LastScan, ListingState, PathName, Protection, ProtectionState,
    QueryAnswer, RootSummary, Staleness, StalenessKind, Status, Tree, TreeSums,
};
use crate::domain::facts::{DirState, Owner};
use crate::domain::paths::{join, relative};
use crate::domain::protection::{Protected, protected_file, protected_path};

const SECOND: i64 = 1_000_000_000;

/// How old an answer may be before it is called stale.
#[derive(Clone, Copy, Debug)]
pub struct MaxAge {
    pub structure_seconds: i64,
    pub files_seconds: i64,
}

#[derive(Clone, Copy, Debug)]
pub struct Selection {
    pub depth: u32,
    pub min_allocated: i64,
    pub limit: usize,
    pub large_files: usize,
}

fn known(time: i64) -> Option<i64> {
    (time != 0).then_some(time)
}

fn protection(found: Option<Protected>, complete: bool) -> Protection {
    let state = match (&found, complete) {
        (Some(_), _) => ProtectionState::Protected,
        (None, true) => ProtectionState::NoneFound,
        (None, false) => ProtectionState::Unknown,
    };
    Protection {
        state,
        rule: found.as_ref().map(|found| found.rule),
        path: found.map(|found| PathName::new(&found.path)),
    }
}

pub fn tree(root: &RootRow, item: &Listed, now_ns: i64) -> Tree {
    let node = &item.row.node;
    let sums = item.row.sums.as_ref();
    let missing = sums.map_or(1, |sums| sums.missing);
    let unreadable = sums.map_or(0, |sums| sums.unreadable);
    let complete = missing == 0 && unreadable == 0 && node.state == DirState::Listed;
    // The path alone can decide it, also before the tree was read.
    let protection = protection(
        sums.and_then(|sums| sums.protection.clone())
            .or_else(|| protected_path(&item.path)),
        complete,
    );
    Tree {
        path: PathName::new(&item.path),
        depth: item.depth,
        device: root.dev,
        inode: node.ino,
        mtime_ns: known(node.mtime_ns),
        ctime_ns: known(node.ctime_ns),
        owner_uid: node.uid,
        listing: match node.state {
            DirState::Listed => ListingState::Listed,
            DirState::Pending => ListingState::Pending,
            DirState::Denied => ListingState::Denied,
            DirState::Failed => ListingState::Failed,
            DirState::OtherFilesystem => ListingState::OtherFilesystem,
        },
        own_allocated_bytes: node.own.allocated,
        complete,
        missing_directories: missing,
        unreadable_entries: unreadable,
        sums: sums.map(|sums| TreeSums {
            allocated_bytes: sums.allocated,
            apparent_bytes: sums.apparent,
            reclaimable_bytes: (protection.state == ProtectionState::NoneFound)
                .then_some(sums.reclaimable),
            entries: sums.files + sums.directories,
            files: sums.files,
            directories: sums.directories,
            newest_mtime: known(sums.newest_mtime),
            newest_atime: known(sums.newest_atime),
            newest_atime_outside_git: known(sums.newest_atime_outside_git),
            single_owner: match sums.owner {
                Owner::Mixed => Some(false),
                Owner::One(_) if complete => Some(true),
                Owner::One(_) | Owner::Unknown => None,
            },
            mount_points: sums.mount_points,
            sockets: sums.sockets,
        }),
        protection,
        staleness: staleness(root, &item.row, now_ns),
    }
}

/// Two times matter. The last finished pass compared every name of the root. The oldest measurement in this tree
/// bounds the age of file sizes and times, and because a measurement is also a listing, it bounds the names as well.
fn staleness(root: &RootRow, row: &DirectoryRow, now_ns: i64) -> Staleness {
    let never_listed = row.sums.as_ref().is_none_or(|sums| {
        sums.missing > 0 && sums.oldest_measured_at_ns == 0 || row.node.state == DirState::Pending
    });
    let measured = row
        .sums
        .as_ref()
        .map_or(0, |sums| sums.oldest_measured_at_ns);
    let structure = root.structure_as_of_ns.max(measured);
    let age = |time_ns: i64| known(time_ns).map(|time| ((now_ns - time) / SECOND).max(0));
    Staleness {
        kind: if root.unavailable_since_ns != 0 {
            StalenessKind::RootUnavailable
        } else if never_listed {
            StalenessKind::Unknown
        } else if measured < root.structure_as_of_ns {
            StalenessKind::FileFactsOlderThanStructure
        } else {
            StalenessKind::SinceLastScan
        },
        structure_as_of: known(structure).map(|time| time / SECOND),
        structure_age_seconds: age(structure),
        files_measured_since: known(measured).map(|time| time / SECOND),
        files_age_seconds: age(measured),
        unavailable_since: known(root.unavailable_since_ns).map(|time| time / SECOND),
    }
}

/// Missing parts weigh more than age.
pub fn status(tree: &Tree, max_age: &MaxAge) -> Status {
    let older = |age: Option<i64>, limit: i64| age.is_none_or(|age| age > limit);
    if !tree.complete {
        Status::Partial
    } else if tree.staleness.kind == StalenessKind::RootUnavailable
        || older(
            tree.staleness.structure_age_seconds,
            max_age.structure_seconds,
        )
        || older(tree.staleness.files_age_seconds, max_age.files_seconds)
    {
        Status::Stale
    } else {
        Status::Complete
    }
}

/// The least trustworthy status of several.
fn worst(statuses: impl Iterator<Item = Status>) -> Status {
    statuses
        .max_by_key(|status| match status {
            Status::Complete => 0,
            Status::Stale => 1,
            _ => 2,
        })
        .unwrap_or(Status::Complete)
}

fn find(store: &Store, path: &[u8]) -> Result<(RootRow, Listed), ScanError> {
    let missing = || ScanError::NotIndexed(String::from_utf8_lossy(path).into_owned());
    let root = store.root_of(path)?.ok_or_else(missing)?;
    let names = relative(&root.path, path).unwrap_or_default();
    let row = store.directory(root.id, &names)?.ok_or_else(missing)?;
    let item = Listed {
        path: path.to_vec(),
        depth: 0,
        row,
    };
    Ok((root, item))
}

pub fn one(store: &Store, path: &[u8], now_ns: i64) -> Result<Tree, ScanError> {
    let (root, item) = find(store, path)?;
    Ok(tree(&root, &item, now_ns))
}

/// Where the scan of `path` stopped at another filesystem.
pub fn skipped(store: &Store, path: &[u8]) -> Result<Vec<PathName>, StoreError> {
    let Some(root) = store.root_of(path)? else {
        return Ok(Vec::new());
    };
    let found = store.other_filesystems(&root, path)?;
    Ok(found.iter().map(|path| PathName::new(path)).collect())
}

pub fn query(
    store: &Store,
    path: &[u8],
    selection: &Selection,
    max_age: &MaxAge,
    now_ns: i64,
) -> Result<(Status, QueryAnswer), ScanError> {
    let (root, top) = find(store, path)?;
    let (below, truncated) = store.below(
        &top,
        selection.depth,
        selection.min_allocated,
        selection.limit,
    )?;
    let large_files = store
        .large_files(&top, selection.large_files)?
        .into_iter()
        .map(|(path, file)| LargeFile {
            path: PathName::new(&path),
            protection: protection(protected_large_file(&path, &file.name, file.size), true),
            inode: file.ino,
            links: file.nlink,
            owner_uid: file.uid,
            allocated_bytes: file.allocated,
            size_bytes: file.size,
            mtime: file.mtime,
            atime: file.atime,
        })
        .collect();
    let trees: Vec<Tree> = std::iter::once(&top)
        .chain(&below)
        .map(|item| tree(&root, item, now_ns))
        .collect();
    // The sums of the queried directory include everything below it, so its status covers the others.
    let status = status(&trees[0], max_age);
    let answer = QueryAnswer {
        trees,
        truncated,
        large_files,
        skipped_filesystems: skipped(store, path)?,
    };
    Ok((status, answer))
}

fn protected_large_file(path: &[u8], name: &[u8], size: i64) -> Option<Protected> {
    let folder = &path[..path.len() - name.len() - 1];
    protected_path(path).or_else(|| {
        let rule = protected_file(folder, name, size)?;
        Some(Protected {
            rule,
            path: join(folder, name).into(),
        })
    })
}

/// Every indexed root whose first scan stored something.
fn root_trees(store: &Store, now_ns: i64) -> Result<Vec<(RootRow, Tree)>, StoreError> {
    let mut trees = Vec::new();
    for root in store.roots()? {
        if let Some(row) = store.directory(root.id, &[])? {
            let item = Listed {
                path: root.path.clone(),
                depth: 0,
                row,
            };
            let tree = tree(&root, &item, now_ns);
            trees.push((root, tree));
        }
    }
    Ok(trees)
}

pub fn roots(
    store: &Store,
    max_age: &MaxAge,
    now_ns: i64,
) -> Result<(Status, QueryAnswer), ScanError> {
    let mut trees = Vec::new();
    let mut skipped_filesystems = Vec::new();
    for (root, tree) in root_trees(store, now_ns)? {
        skipped_filesystems.extend(skipped(store, &root.path)?);
        trees.push(tree);
    }
    let answer = QueryAnswer {
        trees,
        truncated: false,
        large_files: Vec::new(),
        skipped_filesystems,
    };
    let status = worst(answer.trees.iter().map(|tree| status(tree, max_age)));
    Ok((status, answer))
}

pub fn export(
    store: &Store,
    host: &dyn Host,
    max_age: &MaxAge,
    now_ns: i64,
) -> Result<(Status, ExportAnswer), ScanError> {
    let name = host.name()?;
    let mut roots = Vec::new();
    for (row, root) in root_trees(store, now_ns)? {
        let last_scan = match store.last_scan(row.id)? {
            None => None,
            Some(scan) => Some(LastScan {
                counters: scan
                    .report
                    .as_deref()
                    .map(serde_json::from_str::<Counters>)
                    .transpose()?,
                state: scan.state,
                started_at: scan.started_at_ns / SECOND,
                finished_at: scan.finished_at_ns.map(|time| time / SECOND),
            }),
        };
        roots.push(RootSummary {
            host: name.clone(),
            root,
            pass_open: row.pass.is_some(),
            skipped_filesystems: skipped(store, &row.path)?,
            last_scan,
        });
    }
    let status = worst(roots.iter().map(|summary| status(&summary.root, max_age)));
    Ok((status, ExportAnswer { roots }))
}

/// The status of a run that just ended: age plays no part, only what it did not read.
pub fn scan_status(result: &ScanResult) -> Status {
    if result.complete {
        Status::Complete
    } else {
        Status::Partial
    }
}
