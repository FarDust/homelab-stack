//! The instance marker on the volume and the rule that decides whether openGym may start on it.
use std::collections::BTreeMap;

use serde::{Deserialize, Serialize};
use thiserror::Error;

/// One profile's `state-<profile>.json`, which holds all its workouts.
#[derive(Clone, Copy, Debug, Default, Deserialize, PartialEq, Eq, Serialize)]
pub struct StateSize {
    pub bytes: u64,
    pub workouts: u64,
}

/// What the last good copy looked like; the next copy is judged against it.
#[derive(Clone, Debug, Default, Deserialize, PartialEq, Eq, Serialize)]
pub struct Baseline {
    pub users: u64,
    pub db_bytes: u64,
    pub states: BTreeMap<String, StateSize>,
    pub secret_sha256: Option<String>,
    /// `db.json.unreadable-*` files an operator has already accepted.
    pub accepted_unreadable: Vec<String>,
}

#[derive(Clone, Debug, Deserialize, PartialEq, Eq, Serialize)]
pub struct Marker {
    pub instance_id: String,
    pub epoch: u64,
    pub baseline: Baseline,
    pub last_verified_unix: Option<i64>,
    pub last_restore_check_unix: Option<i64>,
}

impl Marker {
    pub fn new(instance_id: &str, epoch: u64) -> Self {
        Self {
            instance_id: instance_id.to_string(),
            epoch,
            baseline: Baseline::default(),
            last_verified_unix: None,
            last_restore_check_unix: None,
        }
    }
}

#[derive(Clone, Copy, Debug)]
pub struct VolumeFacts {
    pub db_exists: bool,
    pub secret_exists: bool,
}

#[derive(Debug, Error, PartialEq, Eq)]
pub enum Refusal {
    #[error(
        "the volume has no instance marker: it is empty or the wrong one; run `init` for a new instance or `restore` for a move"
    )]
    NoMarker,
    #[error("the volume belongs to instance {found}, the stack expects {expected}")]
    OtherInstance { found: String, expected: String },
    #[error("the volume holds epoch {found}, the stack expects {expected}")]
    OtherEpoch { found: u64, expected: u64 },
    #[error("the volume held {users} profiles, but {missing} is missing")]
    DataMissing { users: u64, missing: &'static str },
    #[error(
        "the backup store already holds epoch {remote}, newer than {local}: this volume was replaced by a move"
    )]
    Superseded { remote: u64, local: u64 },
}

/// `remote_epoch` is None when the store is unreachable or holds nothing yet; that alone never stops a start.
pub fn may_start(
    marker: Option<&Marker>,
    instance_id: &str,
    epoch: u64,
    facts: VolumeFacts,
    remote_epoch: Option<u64>,
) -> Result<(), Refusal> {
    let marker = marker.ok_or(Refusal::NoMarker)?;
    if marker.instance_id != instance_id {
        return Err(Refusal::OtherInstance {
            found: marker.instance_id.clone(),
            expected: instance_id.to_string(),
        });
    }
    if marker.epoch != epoch {
        return Err(Refusal::OtherEpoch {
            found: marker.epoch,
            expected: epoch,
        });
    }
    let users = marker.baseline.users;
    if users > 0 && !facts.db_exists {
        return Err(Refusal::DataMissing {
            users,
            missing: "db.json",
        });
    }
    if marker.baseline.secret_sha256.is_some() && !facts.secret_exists {
        return Err(Refusal::DataMissing {
            users,
            missing: "secret",
        });
    }
    match remote_epoch {
        Some(remote) if remote > epoch => Err(Refusal::Superseded {
            remote,
            local: epoch,
        }),
        _ => Ok(()),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const WHOLE: VolumeFacts = VolumeFacts {
        db_exists: true,
        secret_exists: true,
    };

    fn used() -> Marker {
        let mut m = Marker::new("gym", 2);
        m.baseline.users = 1;
        m.baseline.secret_sha256 = Some("s".into());
        m
    }

    #[test]
    fn starts_on_its_own_volume_also_without_the_store() {
        assert_eq!(may_start(Some(&used()), "gym", 2, WHOLE, None), Ok(()));
        assert_eq!(may_start(Some(&used()), "gym", 2, WHOLE, Some(2)), Ok(()));
    }

    #[test]
    fn a_new_instance_may_start_without_data() {
        let none = VolumeFacts {
            db_exists: false,
            secret_exists: false,
        };
        assert_eq!(
            may_start(Some(&Marker::new("gym", 1)), "gym", 1, none, None),
            Ok(())
        );
    }

    #[test]
    fn refuses_every_other_volume() {
        let cases = [
            (None, "gym", 2, WHOLE, None, "no instance marker"),
            (Some(used()), "other", 2, WHOLE, None, "belongs to instance"),
            (Some(used()), "gym", 3, WHOLE, None, "holds epoch 2"),
            (
                Some(used()),
                "gym",
                2,
                VolumeFacts {
                    db_exists: false,
                    ..WHOLE
                },
                None,
                "db.json is missing",
            ),
            (
                Some(used()),
                "gym",
                2,
                VolumeFacts {
                    secret_exists: false,
                    ..WHOLE
                },
                None,
                "secret is missing",
            ),
            (Some(used()), "gym", 2, WHOLE, Some(3), "replaced by a move"),
        ];
        for (marker, id, epoch, facts, remote, expected) in cases {
            let refusal = may_start(marker.as_ref(), id, epoch, facts, remote)
                .unwrap_err()
                .to_string();
            assert!(refusal.contains(expected), "{refusal}");
        }
    }
}
