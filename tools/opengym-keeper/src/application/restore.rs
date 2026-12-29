//! Creating a new instance and bringing a copy onto a volume.
use std::fs;
use std::path::Path;

use anyhow::{Context, Result, bail, ensure};

use super::ports::{Clock, SnapshotStore};
use crate::adapters::files;
use crate::adapters::marker_file::Guard;
use crate::config::StateArgs;
use crate::domain::marker::{Baseline, Marker};
use crate::domain::snapshot::{Snapshot, newest_verified};
use crate::domain::verdict::{self, Verdict};

/// A new instance on an empty volume. It never replaces data and never hides an existing copy.
pub async fn init<S: SnapshotStore>(state: &StateArgs, store: &S) -> Result<()> {
    let guard = Guard::open(state.guard())?;
    let _lock = guard.lock()?;
    fs::create_dir_all(state.data())?;
    fs::create_dir_all(state.stage())?;
    if let Some(marker) = guard.load()? {
        ensure!(
            marker.instance_id == state.instance_id && marker.epoch == state.epoch,
            "the volume already belongs to {} epoch {}",
            marker.instance_id,
            marker.epoch
        );
        return store.init().await;
    }
    ensure!(
        files::scan(&state.data())?.is_empty(),
        "the data directory is not empty but has no marker; restore a copy instead"
    );
    store.init().await?;
    let found = store.list().await?.len();
    ensure!(
        found == 0,
        "the store already holds {found} snapshots of this instance; use `restore`"
    );
    guard.save(&Marker::new(&state.instance_id, state.epoch))
}

/// Fetches a snapshot into `target` and proves that every byte is the one that was saved.
pub async fn fetch_and_compare<S: SnapshotStore>(
    store: &S,
    snapshots: &[Snapshot],
    only_final: bool,
    id: Option<&str>,
    target: &Path,
) -> Result<(Snapshot, Baseline)> {
    let snapshot = match id {
        Some(id) => {
            let mut hits = snapshots.iter().filter(|s| s.id.starts_with(id));
            let hit = hits
                .next()
                .with_context(|| format!("no snapshot {id} of this instance"))?;
            ensure!(hits.next().is_none(), "snapshot id {id} is ambiguous");
            hit
        }
        None => newest_verified(snapshots, only_final)
            .context("the store holds no verified snapshot of this instance")?,
    };
    ensure!(
        snapshot.verified,
        "snapshot {} is not a verified copy",
        snapshot.id
    );
    ensure!(
        snapshot.is_final || !only_final,
        "snapshot {} was not made after a stop",
        snapshot.id
    );
    store.fetch(&snapshot.id, target).await?;
    let (recorded, found, contents) = files::read_restored(target)?;
    let differences = recorded.differences(&found);
    ensure!(
        differences.is_empty(),
        "restored files differ from the snapshot's manifest: {}",
        differences.join(", ")
    );
    ensure!(
        found.fingerprint() == snapshot.fingerprint,
        "the snapshot's manifest differs from its fingerprint"
    );
    let judgement = verdict::judge(&found, &contents, &Baseline::default());
    // Compared with nothing, only a kept unreadable file can still look suspect, and its snapshot was accepted.
    if judgement.verdict == Verdict::Damaged {
        bail!(
            "the restored data is damaged: {}",
            judgement.reasons.join("; ")
        );
    }
    Ok((snapshot.clone(), judgement.baseline))
}

/// Puts a snapshot on this volume as generation `state.epoch`. Older content is renamed aside, never deleted.
pub async fn restore<S: SnapshotStore, C: Clock>(
    state: &StateArgs,
    store: &S,
    clock: &C,
    only_final: bool,
    id: Option<&str>,
) -> Result<Snapshot> {
    let guard = Guard::open(state.guard())?;
    let _lock = guard.lock()?;
    if let Some(marker) = guard.load()? {
        ensure!(
            marker.instance_id == state.instance_id,
            "the volume belongs to instance {}",
            marker.instance_id
        );
        // The same epoch is a restore that is repeated before openGym's first copy; what it finds is kept aside.
        ensure!(
            marker.epoch <= state.epoch,
            "the volume already holds epoch {}, newer than {}",
            marker.epoch,
            state.epoch
        );
    }
    let snapshots = store.list().await?;
    let newest = snapshots.iter().map(|s| s.epoch).max().unwrap_or(0);
    ensure!(
        newest < state.epoch,
        "the store already holds epoch {newest}; a restore needs a higher one than {}",
        state.epoch
    );

    let incoming = state.stage().join("restore");
    files::remove_tree(&incoming)?;
    fs::create_dir_all(&incoming)?;
    let (snapshot, baseline) =
        fetch_and_compare(store, &snapshots, only_final, id, &incoming).await?;

    let data = state.data();
    if data.exists() && fs::read_dir(&data)?.next().is_some() {
        let aside = state.state_dir.join("aside");
        fs::create_dir_all(&aside)?;
        fs::rename(
            &data,
            aside.join(format!("before-epoch-{}-{}", state.epoch, clock.unix())),
        )?;
    } else if data.exists() {
        fs::remove_dir(&data)?;
    }
    fs::rename(incoming.join(files::DATA), &data)?;
    fs::File::open(&state.state_dir)?.sync_all()?;
    files::remove_tree(&incoming)?;
    guard.save(&Marker {
        baseline,
        ..Marker::new(&state.instance_id, state.epoch)
    })?;
    Ok(snapshot)
}
