//! Linux: `openat2`, `statx`-class calls through rustix, directory reading through walkdir's cursor.

use std::collections::{BTreeSet, HashSet};
use std::ffi::{OsStr, OsString};
use std::io;
use std::os::fd::AsFd;
use std::os::unix::ffi::{OsStrExt, OsStringExt};
use std::os::unix::fs::{FileTypeExt, MetadataExt};
use std::path::{Path, PathBuf};

use rustix::fs::{AtFlags, CWD, FileType, Mode, OFlags, ResolveFlags, Stat};
use rustix::io::Errno;
use walkdir::cursor::{Dir, ReadDirBuffer};
use walkdir::os::unix::DirEntryExt;

use crate::application::budget::Meter;
use crate::application::ports::{Host, ProcessId, ReadError, TreeReader};
use crate::domain::facts::{DirStat, Entry, EntryKind, FileStat, Listing};
use crate::domain::filesystem::Filesystem;
use crate::domain::paths::relative;

const BLOCK: i64 = 512;

impl From<Errno> for ReadError {
    fn from(error: Errno) -> Self {
        match error {
            Errno::NOENT | Errno::NOTDIR | Errno::LOOP => Self::Vanished,
            Errno::ACCESS | Errno::PERM => Self::Denied,
            other => Self::Failed(other.into()),
        }
    }
}

/// The field types of `stat` differ between architectures and C libraries.
fn number<T: TryInto<i64>>(value: T) -> i64 {
    value.try_into().unwrap_or(i64::MAX)
}

fn nanoseconds(seconds: i64, nanoseconds: i64) -> i64 {
    seconds
        .saturating_mul(1_000_000_000)
        .saturating_add(nanoseconds)
}

fn dir_stat(stat: &Stat) -> Result<DirStat, ReadError> {
    if FileType::from_raw_mode(stat.st_mode) != FileType::Directory {
        return Err(ReadError::Vanished);
    }
    Ok(DirStat {
        dev: stat.st_dev,
        ino: stat.st_ino,
        mtime_ns: nanoseconds(number(stat.st_mtime), number(stat.st_mtime_nsec)),
        ctime_ns: nanoseconds(number(stat.st_ctime), number(stat.st_ctime_nsec)),
        uid: stat.st_uid,
        allocated: number(stat.st_blocks) * BLOCK,
    })
}

fn file_stat(stat: &Stat) -> FileStat {
    let kind = FileType::from_raw_mode(stat.st_mode);
    FileStat {
        ino: stat.st_ino,
        nlink: number(stat.st_nlink).unsigned_abs(),
        uid: stat.st_uid,
        allocated: number(stat.st_blocks) * BLOCK,
        size: number(stat.st_size),
        mtime_ns: nanoseconds(number(stat.st_mtime), number(stat.st_mtime_nsec)),
        ctime_ns: nanoseconds(number(stat.st_ctime), number(stat.st_ctime_nsec)),
        atime_ns: nanoseconds(number(stat.st_atime), number(stat.st_atime_nsec)),
        regular: kind == FileType::RegularFile,
        socket: kind == FileType::Socket,
    }
}

/// Opens a directory without following any link on the way, and without changing its read time when that is allowed.
fn open(path: &[u8]) -> Result<Dir, Errno> {
    let flags = OFlags::RDONLY | OFlags::DIRECTORY | OFlags::NOFOLLOW | OFlags::CLOEXEC;
    let resolve = ResolveFlags::NO_SYMLINKS | ResolveFlags::NO_MAGICLINKS;
    let open = |flags| rustix::fs::openat2(CWD, path, flags, Mode::empty(), resolve);
    // O_NOATIME is refused to anyone but the owner and root.
    let handle = match open(flags | OFlags::NOATIME) {
        Err(Errno::PERM) => open(flags)?,
        other => other?,
    };
    Ok(Dir::from(handle))
}

#[derive(Default)]
pub struct LocalTree;

impl TreeReader for LocalTree {
    fn stat_dir(&self, path: &[u8]) -> Result<DirStat, ReadError> {
        let flags = AtFlags::SYMLINK_NOFOLLOW | AtFlags::NO_AUTOMOUNT;
        dir_stat(&rustix::fs::statat(CWD, path, flags)?)
    }

    fn list(&self, path: &[u8], dev: u64, meter: &mut Meter<'_>) -> Result<Listing, ReadError> {
        if !meter.listing() {
            return Err(ReadError::Stopped);
        }
        let opened = open(path)?;
        let dir = dir_stat(&rustix::fs::fstat(opened.as_fd())?)?;
        if dir.dev != dev {
            return Err(ReadError::OtherFilesystem);
        }
        let mut names: Vec<(u64, Vec<u8>, bool)> = Vec::new();
        let mut vanished = 0;
        let mut reader = opened.read_dir(ReadDirBuffer::new())?;
        while let Some(entry) = reader.next() {
            match entry {
                Ok(entry) => names.push((
                    entry.ino(),
                    entry.file_name().as_bytes().to_vec(),
                    entry.file_type().is_dir(),
                )),
                // The filesystem gives no entry types, and this entry went away before it was asked.
                Err(error) if error.kind() == io::ErrorKind::NotFound => vanished += 1,
                Err(error) if error.kind() == io::ErrorKind::PermissionDenied => {
                    return Err(ReadError::Denied);
                }
                Err(error) => return Err(error.into()),
            }
        }
        // Inode order is the order on disk for ext4 and XFS, so neighbours share one read.
        names.sort_unstable();
        let mut listing = Listing {
            dir,
            entries: Vec::with_capacity(names.len()),
            vanished,
            unreadable: 0,
        };
        for (ino, name, is_dir) in names {
            let kind = if is_dir {
                EntryKind::Directory
            } else {
                if !meter.stat() {
                    return Err(ReadError::Stopped);
                }
                let flags = AtFlags::SYMLINK_NOFOLLOW | AtFlags::NO_AUTOMOUNT;
                match rustix::fs::statat(reader.dir().as_fd(), name.as_slice(), flags) {
                    Ok(stat) if FileType::from_raw_mode(stat.st_mode) == FileType::Directory => {
                        EntryKind::Directory
                    }
                    Ok(stat) => EntryKind::Other(file_stat(&stat)),
                    Err(Errno::NOENT) => {
                        listing.vanished += 1;
                        continue;
                    }
                    Err(_) => {
                        listing.unreadable += 1;
                        continue;
                    }
                }
            };
            listing.entries.push(Entry { name, ino, kind });
        }
        Ok(listing)
    }

    fn mount_points(&self) -> io::Result<HashSet<Vec<u8>>> {
        Ok(mounts()?.into_iter().map(|it| it.mount_point).collect())
    }

    fn filesystem(&self, path: &[u8], dev: u64) -> io::Result<Filesystem> {
        let mut found = mounts()?
            .into_iter()
            .filter(|mount| relative(&mount.mount_point, path).is_some())
            // Of several mounts in one place the last one is on top.
            .max_by_key(|mount| mount.mount_point.len())
            .ok_or_else(|| malformed("mountinfo names no mount for this path"))?;
        found.uuid = uuid(dev, &found.source);
        Ok(found)
    }
}

fn malformed(what: &str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, what)
}

fn mounts() -> io::Result<Vec<Filesystem>> {
    std::fs::read("/proc/self/mountinfo")?
        .split(|byte| *byte == b'\n')
        .filter(|line| !line.is_empty())
        .map(|line| mount(line).ok_or_else(|| malformed("malformed mountinfo line")))
        .collect()
}

/// `id parent major:minor tree mount-point options [optional fields] - type source super-options`
fn mount(line: &[u8]) -> Option<Filesystem> {
    let fields: Vec<&[u8]> = line.split(|byte| *byte == b' ').collect();
    let dash = fields.iter().skip(6).position(|field| *field == b"-")? + 6;
    Some(Filesystem {
        kind: String::from_utf8_lossy(fields.get(dash + 1)?).into_owned(),
        uuid: None,
        source: unescape(fields.get(dash + 2)?),
        mount_point: unescape(fields.get(4)?),
        mounted_tree: unescape(fields.get(3)?),
    })
}

/// The UUID that udev found on the device. btrfs has device numbers of its own, so the mounted device is asked for too.
fn uuid(dev: u64, source: &[u8]) -> Option<String> {
    let number = |path: &Path| {
        let device = std::fs::metadata(path).ok()?;
        device.file_type().is_block_device().then(|| device.rdev())
    };
    let source = number(Path::new(OsStr::from_bytes(source)));
    std::fs::read_dir("/dev/disk/by-uuid")
        .ok()?
        .filter_map(Result::ok)
        .filter(|entry| {
            number(&entry.path()).is_some_and(|found| found == dev || Some(found) == source)
        })
        .map(|entry| entry.file_name().to_string_lossy().into_owned())
        .min()
}

/// mountinfo writes space, tab, newline and backslash as three octal digits.
fn unescape(field: &[u8]) -> Vec<u8> {
    let mut plain = Vec::with_capacity(field.len());
    let mut rest = field;
    while let Some((first, after)) = rest.split_first() {
        let code = (*first == b'\\')
            .then(|| after.get(..3))
            .flatten()
            .and_then(|digits| std::str::from_utf8(digits).ok())
            .and_then(|digits| u8::from_str_radix(digits, 8).ok());
        match code {
            Some(byte) => {
                plain.push(byte);
                rest = &after[3..];
            }
            None => {
                plain.push(*first);
                rest = after;
            }
        }
    }
    plain
}

pub struct LocalHost;

impl Host for LocalHost {
    fn name(&self) -> io::Result<String> {
        Ok(std::fs::read_to_string("/proc/sys/kernel/hostname")?
            .trim()
            .to_owned())
    }

    fn this_process(&self) -> io::Result<ProcessId> {
        let pid = i64::from(std::process::id());
        Ok(ProcessId {
            boot_id: boot_id()?,
            pid,
            started: start_time(pid)?,
        })
    }

    fn is_running(&self, process: &ProcessId) -> bool {
        boot_id().is_ok_and(|boot| boot == process.boot_id)
            && start_time(process.pid).is_ok_and(|started| started == process.started)
    }

    fn disks(&self, dev: u64) -> Vec<String> {
        let (major, minor) = (rustix::fs::major(dev), rustix::fs::minor(dev));
        let mut disks = BTreeSet::new();
        if let Ok(device) = std::fs::canonicalize(format!("/sys/dev/block/{major}:{minor}")) {
            collect_disks(&device, &mut disks);
        }
        if disks.is_empty() {
            // tmpfs, overlay, btrfs and network filesystems have no block device of their own.
            disks.insert(format!("dev-{major}:{minor}"));
        }
        disks.into_iter().collect()
    }

    fn bytes_read(&self) -> Option<u64> {
        std::fs::read_to_string("/proc/self/io")
            .ok()?
            .lines()
            .find_map(|line| line.strip_prefix("read_bytes: "))?
            .parse()
            .ok()
    }
}

/// Follows a volume, a RAID or an encrypted device down to whole disks.
fn collect_disks(device: &Path, disks: &mut BTreeSet<String>) {
    let below: Vec<PathBuf> = std::fs::read_dir(device.join("slaves"))
        .map(|entries| {
            entries
                .filter_map(|entry| std::fs::canonicalize(entry.ok()?.path()).ok())
                .collect()
        })
        .unwrap_or_default();
    if below.is_empty() {
        let whole = if device.join("partition").exists() {
            device.parent().unwrap_or(device)
        } else {
            device
        };
        if let Some(name) = whole.file_name() {
            disks.insert(name.to_string_lossy().into_owned());
        }
    }
    for lower in below {
        collect_disks(&lower, disks);
    }
}

fn boot_id() -> io::Result<String> {
    Ok(std::fs::read_to_string("/proc/sys/kernel/random/boot_id")?
        .trim()
        .to_owned())
}

/// Start time in clock ticks since boot: field 22, counted after the command name, which may hold spaces.
fn start_time(pid: i64) -> io::Result<i64> {
    let stat = std::fs::read(format!("/proc/{pid}/stat"))?;
    let after_name = stat.iter().rposition(|byte| *byte == b')').unwrap_or(0);
    String::from_utf8_lossy(&stat[after_name..])
        .split_whitespace()
        .nth(20)
        .and_then(|field| field.parse().ok())
        .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidData, "malformed process stat"))
}

/// Idle I/O class and lowest CPU priority for this process.
pub fn lower_priority() -> io::Result<()> {
    const IOPRIO_WHO_PROCESS: libc::c_int = 1;
    const IOPRIO_CLASS_IDLE: libc::c_int = 3 << 13;
    rustix::process::nice(19)?;
    // SAFETY: ioprio_set takes three integers and touches no memory. 0 names the calling thread, and the scan has one.
    let result = unsafe {
        libc::syscall(
            libc::SYS_ioprio_set,
            IOPRIO_WHO_PROCESS,
            0,
            IOPRIO_CLASS_IDLE,
        )
    };
    if result == 0 {
        Ok(())
    } else {
        Err(io::Error::last_os_error())
    }
}

/// The index names every file of the scanned tree, private directories included: no access for other users.
pub fn restrict_new_files() {
    rustix::process::umask(Mode::from_raw_mode(0o027));
}

pub fn os_bytes(value: &OsStr) -> Vec<u8> {
    value.as_bytes().to_vec()
}

pub fn os_string(bytes: Vec<u8>) -> Option<OsString> {
    Some(OsString::from_vec(bytes))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn mountinfo_escapes_are_undone() {
        assert_eq!(unescape(br"/a\040b\134c"), b"/a b\\c");
        assert_eq!(unescape(br"/a\04"), br"/a\04");
    }

    #[test]
    fn a_mountinfo_line_gives_the_filesystem() {
        let found =
            mount(br"36 35 98:0 /@data /mnt/a\040b rw,noatime shared:1 - btrfs /dev/sda1 rw")
                .unwrap();
        assert_eq!(found.kind, "btrfs");
        assert_eq!(found.source, b"/dev/sda1");
        assert_eq!(found.mount_point, b"/mnt/a b");
        assert_eq!(found.mounted_tree, b"/@data");
        assert_eq!(mount(b"36 35 98:0 / /mnt rw"), None);
    }

    #[test]
    fn the_innermost_mount_holds_a_path() {
        let found = LocalTree.filesystem(b"/proc/self", 0).unwrap();
        assert_eq!(
            (found.kind.as_str(), &found.mount_point[..]),
            ("proc", &b"/proc"[..])
        );
    }

    #[test]
    fn this_process_is_running_and_a_reused_number_is_not() {
        let me = LocalHost.this_process().unwrap();
        assert!(LocalHost.is_running(&me));
        let other = ProcessId {
            started: me.started + 1,
            ..me
        };
        assert!(!LocalHost.is_running(&other));
    }
}
