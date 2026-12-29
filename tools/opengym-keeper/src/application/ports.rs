use std::path::Path;

use anyhow::Result;

use crate::domain::snapshot::Snapshot;

/// Where copies go. A store only ever adds snapshots; nothing here can remove or replace one.
#[allow(async_fn_in_trait)] // used on one thread, without dynamic dispatch
pub trait SnapshotStore {
    async fn init(&self) -> Result<()>;
    async fn save(&self, dir: &Path, tags: &[String]) -> Result<String>;
    async fn list(&self) -> Result<Vec<Snapshot>>;
    async fn fetch(&self, id: &str, target: &Path) -> Result<()>;
    async fn check(&self) -> Result<()>;
}

pub trait Clock {
    fn unix(&self) -> i64;
}

#[derive(Clone, Copy, Debug)]
pub struct SystemClock;

impl Clock for SystemClock {
    fn unix(&self) -> i64 {
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map_or(0, |d| d.as_secs() as i64)
    }
}
