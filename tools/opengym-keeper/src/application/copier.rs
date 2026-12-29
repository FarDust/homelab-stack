//! One copy: stage, judge, save, and only then move the time of the last good copy.
use anyhow::Result;

use super::ports::{Clock, SnapshotStore};
use crate::adapters::files::{self, HashCache, Scan};
use crate::adapters::marker_file::Guard;
use crate::config::StateArgs;
use crate::domain::marker::Marker;
use crate::domain::snapshot::{self, Snapshot};
use crate::domain::verdict::{self, Verdict};

#[derive(Debug)]
pub struct Copier<S, C> {
    pub store: S,
    pub clock: C,
    pub guard: Guard,
    pub marker: Marker,
    state: StateArgs,
    cache: HashCache,
}

#[derive(Debug)]
pub struct CopyReport {
    pub verdict: Verdict,
    pub reasons: Vec<String>,
    pub scan: Scan,
    pub users: u64,
    pub bytes: u64,
    pub snapshots: Vec<Snapshot>,
    /// None when the store already held exactly this data.
    pub new_snapshot: Option<String>,
    /// A newer generation exists: this volume has been replaced.
    pub superseded_by: Option<u64>,
}

impl<S: SnapshotStore, C: Clock> Copier<S, C> {
    pub fn new(store: S, clock: C, guard: Guard, marker: Marker, state: StateArgs) -> Self {
        Self {
            store,
            clock,
            guard,
            marker,
            state,
            cache: HashCache::default(),
        }
    }

    pub async fn copy(&mut self, is_final: bool) -> Result<CopyReport> {
        let staged = files::stage(&self.state.data(), &self.state.stage(), &mut self.cache)?;
        let mut judgement =
            verdict::judge(&staged.manifest, &staged.contents, &self.marker.baseline);
        let fingerprint = staged.manifest.fingerprint();
        if judgement.verdict == Verdict::Suspect {
            if self.guard.is_accepted(&judgement.losses)? {
                judgement.verdict = Verdict::Verified;
            } else {
                self.guard.note_suspect(&judgement.losses)?;
            }
        }
        let mut snapshots = self.store.list().await?;
        let superseded_by = snapshots
            .iter()
            .map(|s| s.epoch)
            .max()
            .filter(|e| *e > self.state.epoch);
        // Reported before anything is saved: a store that refuses the copy must not keep the old writer alive.
        if superseded_by.is_some() && !is_final {
            return Ok(CopyReport {
                verdict: judgement.verdict,
                reasons: judgement.reasons,
                scan: staged.scan,
                users: judgement.baseline.users,
                bytes: staged.manifest.bytes(),
                snapshots,
                new_snapshot: None,
                superseded_by,
            });
        }
        let already_there = !is_final
            && snapshots
                .iter()
                .max_by_key(|s| (s.epoch, s.unix))
                .is_some_and(|s| {
                    s.epoch == self.state.epoch
                        && s.fingerprint == fingerprint
                        && s.verified == (judgement.verdict == Verdict::Verified)
                });
        let mut new_snapshot = None;
        if !already_there {
            let users = judgement.baseline.users;
            let tags = snapshot::tags(
                &self.state.instance_id,
                self.state.epoch,
                users,
                &fingerprint,
                judgement.verdict,
                is_final,
            );
            let id = self.store.save(&staged.dir, &tags).await?;
            snapshots.extend(Snapshot::from_tags(id.clone(), self.clock.unix(), &tags));
            new_snapshot = Some(id);
        }
        if judgement.verdict == Verdict::Verified {
            self.marker.baseline = judgement.baseline.clone();
            self.marker.last_verified_unix = Some(self.clock.unix());
            self.guard.save(&self.marker)?;
            self.guard.clear_suspect()?;
        }
        Ok(CopyReport {
            verdict: judgement.verdict,
            reasons: judgement.reasons,
            scan: staged.scan,
            users: judgement.baseline.users,
            bytes: staged.manifest.bytes(),
            superseded_by,
            snapshots,
            new_snapshot,
        })
    }

    /// Restores the newest good snapshot beside the live data and compares every hash.
    pub async fn restore_check(&mut self) -> Result<Snapshot> {
        let target = self.state.stage().join("restore-check");
        files::remove_tree(&target)?;
        let checked = super::restore::fetch_and_compare(
            &self.store,
            &self.store.list().await?,
            false,
            None,
            &target,
        )
        .await;
        files::remove_tree(&target)?;
        let (snapshot, _) = checked?;
        self.store.check().await?;
        self.marker.last_restore_check_unix = Some(self.clock.unix());
        self.guard.save(&self.marker)?;
        Ok(snapshot)
    }
}
