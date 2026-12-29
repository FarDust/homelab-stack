//! Snapshot tags: the store itself says whose data a snapshot holds and how good it is.
use serde::Serialize;

use super::verdict::Verdict;

#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct Snapshot {
    pub id: String,
    pub unix: i64,
    pub epoch: u64,
    pub users: u64,
    pub fingerprint: String,
    pub verified: bool,
    pub is_final: bool,
}

pub fn instance_tag(instance_id: &str) -> String {
    format!("instance-{instance_id}")
}

pub fn tags(
    instance_id: &str,
    epoch: u64,
    users: u64,
    fingerprint: &str,
    verdict: Verdict,
    is_final: bool,
) -> Vec<String> {
    let mut out = vec![
        instance_tag(instance_id),
        format!("epoch-{epoch}"),
        format!("users-{users}"),
        format!("fp-{fingerprint}"),
        verdict.tag().to_string(),
    ];
    if is_final {
        out.push("final".into());
    }
    out
}

impl Snapshot {
    /// None when the epoch or fingerprint tag is absent: such a snapshot was not made by the keeper.
    pub fn from_tags(id: String, unix: i64, tags: &[String]) -> Option<Self> {
        let value = |prefix: &str| tags.iter().find_map(|t| t.strip_prefix(prefix));
        Some(Self {
            id,
            unix,
            epoch: value("epoch-")?.parse().ok()?,
            users: value("users-")?.parse().ok()?,
            fingerprint: value("fp-")?.to_string(),
            verified: tags.iter().any(|t| t == Verdict::Verified.tag()),
            is_final: tags.iter().any(|t| t == "final"),
        })
    }
}

/// The newest good snapshot; a higher epoch wins over a later time, because an old volume may still have been copied.
pub fn newest_verified(snapshots: &[Snapshot], only_final: bool) -> Option<&Snapshot> {
    snapshots
        .iter()
        .filter(|s| s.verified && (s.is_final || !only_final))
        .max_by_key(|s| (s.epoch, s.unix))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn snapshot(epoch: u64, unix: i64, verdict: Verdict, is_final: bool) -> Snapshot {
        let tags = tags("gym", epoch, 3, "abc", verdict, is_final);
        Snapshot::from_tags(format!("{epoch}-{unix}"), unix, &tags).unwrap()
    }

    #[test]
    fn tags_survive_a_round_trip() {
        let s = snapshot(4, 9, Verdict::Verified, true);
        assert_eq!(
            (
                s.epoch,
                s.users,
                s.fingerprint.as_str(),
                s.verified,
                s.is_final
            ),
            (4, 3, "abc", true, true)
        );
        assert_eq!(
            Snapshot::from_tags("x".into(), 1, &["instance-gym".into()]),
            None
        );
    }

    #[test]
    fn damaged_and_older_generations_are_never_chosen() {
        let all = [
            snapshot(2, 10, Verdict::Verified, false),
            snapshot(1, 99, Verdict::Verified, true),
            snapshot(2, 50, Verdict::Damaged, true),
            snapshot(2, 60, Verdict::Suspect, false),
        ];
        assert_eq!(newest_verified(&all, false).unwrap().id, "2-10");
        assert_eq!(newest_verified(&all, true).unwrap().id, "1-99");
    }
}
