//! What one directory listing measures.

use super::protection::{Hint, hint};

/// Files at or above this allocated size get their own row; every other file is only part of its directory's sums.
pub const LARGE_FILE_BYTES: i64 = 64 * 1024 * 1024;

/// A directory whose change time is this close to the listing could change again within the same timestamp.
/// Its change time is stored as unknown, so the next scan lists it again.
pub const SETTLE_NS: i64 = 2_000_000_000;

/// Every git command reads these, so their read time says nothing about use of the tree.
const GIT_FILES: [&[u8]; 4] = [b".git", b".gitignore", b".gitattributes", b".gitmodules"];
pub const GIT_DIRECTORY: &[u8] = b".git";

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum DirState {
    /// Seen in its parent, never listed.
    Pending = 0,
    Listed = 1,
    /// The last attempt to list it was refused; older facts, if any, are kept.
    Denied = 2,
    /// The last attempt to list it failed for another reason; older facts, if any, are kept.
    Failed = 3,
    /// Another filesystem starts here although no mount says so, as in a btrfs subvolume. It is not entered.
    OtherFilesystem = 4,
}

impl DirState {
    pub fn from_code(code: i64) -> Option<Self> {
        [
            Self::Pending,
            Self::Listed,
            Self::Denied,
            Self::Failed,
            Self::OtherFilesystem,
        ]
        .into_iter()
        .find(|state| *state as i64 == code)
    }

    pub fn is_complete(self) -> bool {
        self == Self::Listed
    }
}

/// Who owns a set of entries.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Hash)]
pub enum Owner {
    #[default]
    Unknown,
    One(u32),
    Mixed,
}

impl Owner {
    pub fn merge(self, other: Self) -> Self {
        match (self, other) {
            (Self::Unknown, known) | (known, Self::Unknown) => known,
            (Self::One(a), Self::One(b)) if a == b => self,
            _ => Self::Mixed,
        }
    }

    pub fn code(self) -> Option<i64> {
        match self {
            Self::Unknown => None,
            Self::One(uid) => Some(i64::from(uid)),
            Self::Mixed => Some(-1),
        }
    }

    pub fn from_code(code: Option<i64>) -> Self {
        match code {
            None => Self::Unknown,
            Some(code) => u32::try_from(code).map_or(Self::Mixed, Self::One),
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct DirStat {
    pub dev: u64,
    pub ino: u64,
    pub mtime_ns: i64,
    pub ctime_ns: i64,
    pub uid: u32,
    pub allocated: i64,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct FileStat {
    pub ino: u64,
    pub nlink: u64,
    pub uid: u32,
    pub allocated: i64,
    pub size: i64,
    pub mtime_ns: i64,
    pub ctime_ns: i64,
    pub atime_ns: i64,
    pub regular: bool,
    pub socket: bool,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum EntryKind {
    /// Not measured here: a directory is measured when it is listed itself.
    Directory,
    Other(FileStat),
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Entry {
    pub name: Vec<u8>,
    pub ino: u64,
    pub kind: EntryKind,
}

/// One directory, read from an open handle. `dir` was read before the entries.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Listing {
    pub dir: DirStat,
    pub entries: Vec<Entry>,
    /// Entries that disappeared between the listing and their stat.
    pub vanished: u64,
    /// Entries whose stat was refused or failed, so the sums miss them.
    pub unreadable: i64,
}

/// Sums over one directory without its subdirectories. Times are whole seconds, 0 when there is none.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct OwnFacts {
    /// Blocks of the directory itself and of its entries with a single link.
    pub allocated: i64,
    /// Sizes of its regular files with a single link.
    pub apparent: i64,
    /// Entries that are not directories, every hard link included.
    pub files: i64,
    pub newest_mtime: i64,
    /// Regular files only: reading a directory or a link changes the read time of that entry.
    pub newest_atime: i64,
    pub newest_atime_outside_git: i64,
    pub owner: Owner,
    pub mount_points: i64,
    pub sockets: i64,
    pub unreadable: i64,
}

/// The names of one directory that share an inode with another name somewhere.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct HardLink {
    pub ino: u64,
    pub links_here: i64,
    pub nlink: i64,
    pub allocated: i64,
    pub size: i64,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct LargeFile {
    pub name: Vec<u8>,
    pub stat: FileStat,
}

/// Rows below the directory level: only what a sum cannot express.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct FileRows {
    pub links: Vec<HardLink>,
    /// Inodes with one name. A second name elsewhere does not change this directory, so they must be findable.
    pub single: Vec<u64>,
    pub large: Vec<LargeFile>,
    /// For each hint about protected files, the first name that gives it.
    pub hints: Vec<(Hint, Vec<u8>)>,
}

/// A timestamp in the future (a wrong clock, a crafted archive) says less than the change time, which nobody can set.
fn plausible_seconds(time_ns: i64, ctime_ns: i64, now_ns: i64) -> i64 {
    let time = if time_ns > now_ns { ctime_ns } else { time_ns };
    time.div_euclid(1_000_000_000).max(0)
}

/// Adds up the entries that are not directories.
pub fn measure(listing: &Listing, now_ns: i64) -> (OwnFacts, FileRows) {
    let dir = &listing.dir;
    let mut own = OwnFacts {
        allocated: dir.allocated,
        newest_mtime: plausible_seconds(dir.mtime_ns, dir.ctime_ns, now_ns),
        owner: Owner::One(dir.uid),
        unreadable: listing.unreadable,
        ..OwnFacts::default()
    };
    let mut rows = FileRows::default();
    for entry in &listing.entries {
        let EntryKind::Other(stat) = entry.kind else {
            continue;
        };
        own.files += 1;
        own.sockets += i64::from(stat.socket);
        own.owner = own.owner.merge(Owner::One(stat.uid));
        own.newest_mtime =
            own.newest_mtime
                .max(plausible_seconds(stat.mtime_ns, stat.ctime_ns, now_ns));
        if stat.regular {
            let read = plausible_seconds(stat.atime_ns, stat.ctime_ns, now_ns);
            own.newest_atime = own.newest_atime.max(read);
            if !GIT_FILES.contains(&entry.name.as_slice()) {
                own.newest_atime_outside_git = own.newest_atime_outside_git.max(read);
            }
        }
        // Before the hard links: a second name of a weight file is still a weight file.
        if let Some(hint) = hint(&entry.name, stat.size).filter(|_| stat.regular) {
            rows.hints.push((hint, entry.name.clone()));
        }
        if stat.nlink > 1 {
            rows.links.push(HardLink {
                ino: stat.ino,
                links_here: 1,
                nlink: i64::try_from(stat.nlink).unwrap_or(i64::MAX),
                allocated: stat.allocated,
                size: if stat.regular { stat.size } else { 0 },
            });
        } else {
            rows.single.push(stat.ino);
            own.allocated += stat.allocated;
            own.apparent += if stat.regular { stat.size } else { 0 };
        }
        if stat.regular && stat.allocated >= LARGE_FILE_BYTES {
            rows.large.push(LargeFile {
                name: entry.name.clone(),
                stat,
            });
        }
    }
    rows.hints.sort_unstable();
    rows.hints.dedup_by_key(|(hint, _)| *hint);
    rows.single.sort_unstable();
    rows.links.sort_by_key(|link| link.ino);
    rows.links.dedup_by(|next, kept| {
        let same = next.ino == kept.ino;
        if same {
            kept.links_here += next.links_here;
        }
        same
    });
    (own, rows)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn owners_merge_to_one_or_mixed() {
        assert_eq!(Owner::One(1).merge(Owner::Unknown), Owner::One(1));
        assert_eq!(Owner::One(1).merge(Owner::One(1)), Owner::One(1));
        assert_eq!(Owner::One(1).merge(Owner::One(2)), Owner::Mixed);
        for owner in [
            Owner::Unknown,
            Owner::One(0),
            Owner::One(u32::MAX),
            Owner::Mixed,
        ] {
            assert_eq!(Owner::from_code(owner.code()), owner);
        }
    }

    #[test]
    fn a_future_time_falls_back_to_the_change_time() {
        let second = 1_000_000_000;
        assert_eq!(plausible_seconds(50 * second, 7 * second, 10 * second), 7);
        assert_eq!(plausible_seconds(5 * second, 7 * second, 10 * second), 5);
        assert_eq!(plausible_seconds(-second, second, 10 * second), 0);
    }
}
