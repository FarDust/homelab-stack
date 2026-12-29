//! The data directory: what is in it, a consistent staged copy of it, and its hashes.
use std::collections::{BTreeMap, HashMap};
use std::fs;
use std::io::{ErrorKind, Read};
use std::os::unix::fs::MetadataExt;
use std::path::{Path, PathBuf};
use std::thread::sleep;
use std::time::Duration;

use anyhow::{Context, Result, bail};
use sha2::{Digest, Sha256};

use crate::domain::manifest::{FileEntry, Manifest};
use crate::domain::verdict::needs_content;

const STABLE_ATTEMPTS: u32 = 5;
pub const DATA: &str = "data";
pub const MANIFEST: &str = "manifest.json";

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub struct Stamp {
    ino: u64,
    size: u64,
    mtime_ns: i128,
}

pub type Scan = BTreeMap<String, Stamp>;

/// openGym's own temporary files: half-written uploads, files about to be renamed, the health probe.
fn is_temporary(name: &str) -> bool {
    name.ends_with(".tmp") || name.starts_with(".health-")
}

pub fn scan(root: &Path) -> Result<Scan> {
    let mut out = Scan::new();
    walk(root, "", &mut out)?;
    Ok(out)
}

fn walk(dir: &Path, prefix: &str, out: &mut Scan) -> Result<()> {
    for entry in fs::read_dir(dir).with_context(|| format!("cannot list {}", dir.display()))? {
        let entry = entry?;
        let Some(name) = entry.file_name().to_str().map(str::to_string) else {
            bail!("a file name in {} is not UTF-8", dir.display());
        };
        if is_temporary(&name) {
            continue;
        }
        // Not followed: a link would let the copy leave the data directory.
        let meta = match fs::symlink_metadata(entry.path()) {
            Ok(meta) => meta,
            Err(e) if e.kind() == ErrorKind::NotFound => continue,
            Err(e) => {
                return Err(e).with_context(|| format!("cannot read {}", entry.path().display()));
            }
        };
        let relative = format!("{prefix}{name}");
        if meta.is_dir() {
            walk(&entry.path(), &format!("{relative}/"), out)?;
        } else if meta.is_file() {
            let mtime_ns = i128::from(meta.mtime()) * 1_000_000_000 + i128::from(meta.mtime_nsec());
            out.insert(
                relative,
                Stamp {
                    ino: meta.ino(),
                    size: meta.size(),
                    mtime_ns,
                },
            );
        } else {
            bail!("{relative} in the data directory is neither a file nor a directory");
        }
    }
    Ok(())
}

#[derive(Debug)]
pub struct Staged {
    pub dir: PathBuf,
    pub scan: Scan,
    pub manifest: Manifest,
    pub contents: BTreeMap<String, Vec<u8>>,
}

/// Remembers the hash of files that did not change, so large uploads are read once.
#[derive(Clone, Debug, Default)]
pub struct HashCache(HashMap<(String, Stamp), String>);

/// Copies `data` to `stage/current/data`, repeating until nothing changed while copying.
pub fn stage(data: &Path, stage: &Path, cache: &mut HashCache) -> Result<Staged> {
    let dir = stage.join("current");
    for attempt in 1..=STABLE_ATTEMPTS {
        remove_tree(&dir)?;
        let before = scan(data)?;
        match copy_all(data, &dir.join(DATA), &before) {
            Ok(()) => {}
            Err(e)
                if e.downcast_ref::<std::io::Error>()
                    .is_some_and(|io| io.kind() == ErrorKind::NotFound) =>
            {
                continue;
            }
            Err(e) => return Err(e),
        }
        if scan(data)? != before {
            sleep(Duration::from_millis(200 * u64::from(attempt)));
            continue;
        }
        let (manifest, contents) = read_tree(&dir.join(DATA), &before, cache)?;
        cache
            .0
            .retain(|(path, stamp), _| before.get(path) == Some(stamp));
        fs::write(dir.join(MANIFEST), serde_json::to_vec_pretty(&manifest)?)?;
        return Ok(Staged {
            dir,
            scan: before,
            manifest,
            contents,
        });
    }
    bail!("the data directory changed during {STABLE_ATTEMPTS} copies in a row")
}

fn copy_all(from: &Path, to: &Path, files: &Scan) -> Result<()> {
    fs::create_dir_all(to)?;
    for path in files.keys() {
        let (source, target) = (from.join(path), to.join(path));
        if let Some(parent) = target.parent() {
            fs::create_dir_all(parent)?;
        }
        // Uploads are large and only ever replaced by rename, so a second name for the same bytes is a safe copy.
        // audit.log is appended and `secret` written in place, so everything else is copied.
        if path.starts_with("uploads/") {
            fs::hard_link(&source, &target)?;
        } else {
            fs::copy(&source, &target)?;
            let modified = fs::metadata(&source)?.modified()?;
            fs::File::options()
                .write(true)
                .open(&target)?
                .set_modified(modified)?;
        }
    }
    Ok(())
}

fn read_tree(
    root: &Path,
    files: &Scan,
    cache: &mut HashCache,
) -> Result<(Manifest, BTreeMap<String, Vec<u8>>)> {
    let mut manifest = Manifest::default();
    let mut contents = BTreeMap::new();
    for (path, stamp) in files {
        let key = (path.clone(), *stamp);
        let entry = if needs_content(path) {
            let bytes = fs::read(root.join(path))?;
            let entry = FileEntry {
                size: bytes.len() as u64,
                sha256: hex::encode(Sha256::digest(&bytes)),
            };
            contents.insert(path.clone(), bytes);
            entry
        } else if let Some(sha256) = cache.0.get(&key).filter(|_| path.starts_with("uploads/")) {
            FileEntry {
                size: stamp.size,
                sha256: sha256.clone(),
            }
        } else {
            let entry = hash_file(&root.join(path))?;
            cache.0.insert(key, entry.sha256.clone());
            entry
        };
        manifest.files.insert(path.clone(), entry);
    }
    Ok((manifest, contents))
}

fn hash_file(path: &Path) -> Result<FileEntry> {
    let mut file = fs::File::open(path)?;
    let mut hash = Sha256::new();
    let mut size = 0;
    let mut buffer = vec![0; 1 << 16];
    loop {
        let n = file.read(&mut buffer)?;
        if n == 0 {
            return Ok(FileEntry {
                size,
                sha256: hex::encode(hash.finalize()),
            });
        }
        hash.update(&buffer[..n]);
        size += n as u64;
    }
}

/// Reads a restored copy from disk (never from the cache) and returns its real manifest.
pub fn read_restored(dir: &Path) -> Result<(Manifest, Manifest, BTreeMap<String, Vec<u8>>)> {
    let recorded = fs::read(dir.join(MANIFEST)).context("the snapshot has no manifest")?;
    let recorded: Manifest =
        serde_json::from_slice(&recorded).context("the snapshot's manifest cannot be read")?;
    let data = dir.join(DATA);
    fs::create_dir_all(&data)?;
    let (found, contents) = read_tree(&data, &scan(&data)?, &mut HashCache::default())?;
    Ok((recorded, found, contents))
}

pub fn remove_tree(dir: &Path) -> Result<()> {
    match fs::remove_dir_all(dir) {
        Err(e) if e.kind() != ErrorKind::NotFound => {
            Err(e).with_context(|| format!("cannot clear {}", dir.display()))
        }
        _ => Ok(()),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn volume() -> (tempfile::TempDir, PathBuf, PathBuf) {
        let root = tempfile::tempdir().unwrap();
        let (data, stage) = (root.path().join("data"), root.path().join("stage"));
        fs::create_dir_all(data.join("uploads/u1")).unwrap();
        fs::write(data.join("db.json"), "{}").unwrap();
        fs::write(data.join("audit.log"), "one\n").unwrap();
        fs::write(data.join("uploads/u1/a.jpg"), "photo").unwrap();
        (root, data, stage)
    }

    #[test]
    fn temporary_files_are_left_out() {
        let (_root, data, stage_dir) = volume();
        fs::create_dir_all(data.join("uploads/.tmp")).unwrap();
        for name in ["db.json.tmp", ".health-7", "uploads/.tmp/half"] {
            fs::write(data.join(name), "x").unwrap();
        }
        let staged = stage(&data, &stage_dir, &mut HashCache::default()).unwrap();
        assert_eq!(
            staged.manifest.files.keys().collect::<Vec<_>>(),
            ["audit.log", "db.json", "uploads/u1/a.jpg"]
        );
    }

    #[test]
    fn an_append_after_staging_does_not_reach_the_copy() {
        use std::io::Write;
        let (_root, data, stage_dir) = volume();
        let staged = stage(&data, &stage_dir, &mut HashCache::default()).unwrap();
        fs::File::options()
            .append(true)
            .open(data.join("audit.log"))
            .unwrap()
            .write_all(b"two\n")
            .unwrap();
        assert_eq!(
            fs::read_to_string(staged.dir.join("data/audit.log")).unwrap(),
            "one\n"
        );
        assert_ne!(scan(&data).unwrap(), staged.scan);
    }

    #[test]
    fn a_restored_copy_is_read_again_from_disk() {
        let (_root, data, stage_dir) = volume();
        let staged = stage(&data, &stage_dir, &mut HashCache::default()).unwrap();
        let (recorded, found, _) = read_restored(&staged.dir).unwrap();
        assert!(recorded.differences(&found).is_empty());
        fs::write(staged.dir.join("data/db.json"), "{ }").unwrap();
        let (recorded, found, _) = read_restored(&staged.dir).unwrap();
        assert_eq!(recorded.differences(&found), ["db.json"]);
    }

    #[test]
    fn links_are_refused() {
        let (_root, data, _) = volume();
        std::os::unix::fs::symlink("/etc/hostname", data.join("link")).unwrap();
        assert!(scan(&data).is_err());
    }
}
