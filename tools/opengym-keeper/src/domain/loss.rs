//! What a copy has lost since the last good one, and whether an operator has already accepted exactly that.
use serde::{Deserialize, Serialize};

#[derive(Clone, Debug, Deserialize, PartialEq, Eq, Serialize)]
pub struct Loss {
    pub what: String,
    /// How much of it still exists.
    pub left: u64,
}

impl Loss {
    pub fn new(what: impl Into<String>, left: u64) -> Self {
        Self {
            what: what.into(),
            left,
        }
    }
}

/// openGym keeps writing while an operator decides, so other changes do not matter. A loss that nobody reported, or
/// one that has grown since, does.
pub fn covered(losses: &[Loss], accepted: &[Loss]) -> bool {
    losses.iter().all(|loss| {
        accepted
            .iter()
            .any(|a| a.what == loss.what && loss.left >= a.left)
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn an_acceptance_covers_the_reported_loss_and_no_other() {
        let accepted = [Loss::new("profiles", 2), Loss::new("state-a.json", 100)];
        assert!(covered(&accepted, &accepted));
        assert!(covered(&[Loss::new("state-a.json", 140)], &accepted));
        assert!(!covered(&[Loss::new("state-a.json", 99)], &accepted));
        assert!(!covered(&[Loss::new("profiles", 1)], &accepted));
        assert!(!covered(&[Loss::new("state-b.json", 100)], &accepted));
    }
}
