//! guard/: the instance marker, the single-writer lock and the operator's acceptance.
use std::fs;
use std::io::{ErrorKind, Write};
use std::path::{Path, PathBuf};

use anyhow::{Context, Result, bail};

use crate::domain::loss::{self, Loss};
use crate::domain::marker::Marker;

const SUSPECT: &str = "suspect";
const ACCEPTED: &str = "accepted";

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
        read_optional(&path)?
            .map(|bytes| {
                serde_json::from_slice(&bytes)
                    .with_context(|| format!("{} is damaged", path.display()))
            })
            .transpose()
    }

    pub fn save(&self, marker: &Marker) -> Result<()> {
        write_durably(
            &self.dir,
            "instance.json",
            &serde_json::to_vec_pretty(marker)?,
        )
    }

    /// Remembers which losses were reported, so an operator can only accept those.
    pub fn note_suspect(&self, losses: &[Loss]) -> Result<()> {
        write_durably(&self.dir, SUSPECT, &serde_json::to_vec(losses)?)
    }

    pub fn accept_suspect(&self) -> Result<()> {
        let reported = read_optional(&self.dir.join(SUSPECT))?
            .context("the last copy was not suspect, so there is nothing to accept")?;
        write_durably(&self.dir, ACCEPTED, &reported)
    }

    pub fn is_accepted(&self, losses: &[Loss]) -> Result<bool> {
        let Some(bytes) = read_optional(&self.dir.join(ACCEPTED))? else {
            return Ok(false);
        };
        let accepted: Vec<Loss> =
            serde_json::from_slice(&bytes).context("the acceptance is damaged")?;
        Ok(loss::covered(losses, &accepted))
    }

    /// Called once a good copy is in the store: neither the report nor the acceptance may outlive it.
    pub fn clear_suspect(&self) -> Result<()> {
        for name in [ACCEPTED, SUSPECT] {
            match fs::remove_file(self.dir.join(name)) {
                Err(e) if e.kind() != ErrorKind::NotFound => return Err(e.into()),
                _ => {}
            }
        }
        Ok(())
    }
}

fn read_optional(path: &Path) -> Result<Option<Vec<u8>>> {
    match fs::read(path) {
        Ok(bytes) => Ok(Some(bytes)),
        Err(e) if e.kind() == ErrorKind::NotFound => Ok(None),
        Err(e) => Err(e).with_context(|| format!("cannot read {}", path.display())),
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
    fn acceptance_covers_only_the_reported_losses() {
        let dir = tempfile::tempdir().unwrap();
        let guard = Guard::open(dir.path().into()).unwrap();
        assert!(guard.accept_suspect().is_err());
        let (one, two) = ([Loss::new("profiles", 1)], [Loss::new("state-a.json", 0)]);
        guard.note_suspect(&one).unwrap();
        assert!(!guard.is_accepted(&one).unwrap());
        guard.accept_suspect().unwrap();
        assert!(guard.is_accepted(&one).unwrap());
        assert!(!guard.is_accepted(&two).unwrap());
        guard.clear_suspect().unwrap();
        assert!(!guard.is_accepted(&one).unwrap());
        assert!(guard.accept_suspect().is_err());
    }
}
