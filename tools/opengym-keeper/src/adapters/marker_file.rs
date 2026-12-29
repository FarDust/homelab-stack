//! guard/: the instance marker, the single-writer lock and the operator's acceptance.
use std::fs;
use std::io::{ErrorKind, Write};
use std::path::{Path, PathBuf};

use anyhow::{Context, Result, bail};

use crate::domain::marker::Marker;

#[derive(Debug)]
pub struct Guard {
    dir: PathBuf,
}

/// Held while the process lives; the kernel releases it when the process ends in any way.
#[derive(Debug)]
pub struct WriterLock(#[allow(dead_code)] fs::File);

impl Guard {
    pub fn open(dir: PathBuf) -> Result<Self> {
        fs::create_dir_all(&dir).with_context(|| format!("cannot create {}", dir.display()))?;
        Ok(Self { dir })
    }

    pub fn lock(&self) -> Result<WriterLock> {
        let path = self.dir.join("writer.lock");
        let file = fs::File::options()
            .create(true)
            .truncate(false)
            .write(true)
            .open(&path)?;
        match file.try_lock() {
            Ok(()) => Ok(WriterLock(file)),
            Err(fs::TryLockError::WouldBlock) => bail!("another process already uses this volume"),
            Err(fs::TryLockError::Error(e)) => {
                Err(e).with_context(|| format!("cannot lock {}", path.display()))
            }
        }
    }

    pub fn load(&self) -> Result<Option<Marker>> {
        let path = self.dir.join("instance.json");
        match fs::read(&path) {
            Ok(bytes) => {
                Ok(Some(serde_json::from_slice(&bytes).with_context(|| {
                    format!("{} is damaged", path.display())
                })?))
            }
            Err(e) if e.kind() == ErrorKind::NotFound => Ok(None),
            Err(e) => Err(e).with_context(|| format!("cannot read {}", path.display())),
        }
    }

    pub fn save(&self, marker: &Marker) -> Result<()> {
        write_durably(
            &self.dir,
            "instance.json",
            &serde_json::to_vec_pretty(marker)?,
        )
    }

    pub fn request_acceptance(&self) -> Result<()> {
        write_durably(&self.dir, "accept", b"")
    }

    /// True once for each request.
    pub fn take_acceptance(&self) -> Result<bool> {
        match fs::remove_file(self.dir.join("accept")) {
            Ok(()) => Ok(true),
            Err(e) if e.kind() == ErrorKind::NotFound => Ok(false),
            Err(e) => Err(e.into()),
        }
    }
}

fn write_durably(dir: &Path, name: &str, bytes: &[u8]) -> Result<()> {
    let temporary = dir.join(format!("{name}.tmp"));
    let mut file = fs::File::create(&temporary)?;
    file.write_all(bytes)?;
    file.sync_all()?;
    fs::rename(&temporary, dir.join(name))?;
    fs::File::open(dir)?.sync_all()?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_one_writer_at_a_time() {
        let dir = tempfile::tempdir().unwrap();
        let (a, b) = (
            Guard::open(dir.path().into()).unwrap(),
            Guard::open(dir.path().into()).unwrap(),
        );
        let held = a.lock().unwrap();
        assert!(
            b.lock()
                .unwrap_err()
                .to_string()
                .contains("another process")
        );
        drop(held);
        b.lock().unwrap();
    }

    #[test]
    fn a_damaged_marker_is_an_error_not_a_new_instance() {
        let dir = tempfile::tempdir().unwrap();
        let guard = Guard::open(dir.path().into()).unwrap();
        assert_eq!(guard.load().unwrap(), None);
        guard.save(&Marker::new("gym", 1)).unwrap();
        assert_eq!(guard.load().unwrap().unwrap().epoch, 1);
        fs::write(dir.path().join("instance.json"), "{").unwrap();
        assert!(guard.load().is_err());
    }

    #[test]
    fn acceptance_counts_once() {
        let dir = tempfile::tempdir().unwrap();
        let guard = Guard::open(dir.path().into()).unwrap();
        guard.request_acceptance().unwrap();
        assert!(guard.take_acceptance().unwrap());
        assert!(!guard.take_acceptance().unwrap());
    }
}
