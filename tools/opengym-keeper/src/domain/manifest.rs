//! What one copy contains. Stored beside the data in the snapshot and compared on every restore.
use std::collections::BTreeMap;

use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};

#[derive(Clone, Debug, Deserialize, PartialEq, Eq, Serialize)]
pub struct FileEntry {
    pub size: u64,
    pub sha256: String,
}

/// Holds no time, so two copies of the same data have the same fingerprint.
#[derive(Clone, Debug, Default, Deserialize, PartialEq, Eq, Serialize)]
pub struct Manifest {
    pub files: BTreeMap<String, FileEntry>,
}

impl Manifest {
    pub fn fingerprint(&self) -> String {
        let mut hash = Sha256::new();
        for (path, entry) in &self.files {
            hash.update(path.as_bytes());
            hash.update([0]);
            hash.update(entry.size.to_be_bytes());
            hash.update(entry.sha256.as_bytes());
        }
        hex::encode(hash.finalize())
    }

    pub fn bytes(&self) -> u64 {
        self.files.values().map(|f| f.size).sum()
    }

    /// Paths that are missing, added or different in `other`.
    pub fn differences(&self, other: &Manifest) -> Vec<String> {
        let mut out: Vec<String> = self
            .files
            .iter()
            .filter(|(path, entry)| other.files.get(*path) != Some(entry))
            .map(|(path, _)| path.clone())
            .collect();
        out.extend(
            other
                .files
                .keys()
                .filter(|p| !self.files.contains_key(*p))
                .cloned(),
        );
        out
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn manifest(items: &[(&str, &str)]) -> Manifest {
        let files = items
            .iter()
            .map(|(p, h)| {
                (
                    p.to_string(),
                    FileEntry {
                        size: 1,
                        sha256: h.to_string(),
                    },
                )
            })
            .collect();
        Manifest { files }
    }

    #[test]
    fn fingerprint_follows_content_and_name() {
        let a = manifest(&[("a", "1"), ("b", "2")]);
        assert_eq!(
            a.fingerprint(),
            manifest(&[("b", "2"), ("a", "1")]).fingerprint()
        );
        assert_ne!(
            a.fingerprint(),
            manifest(&[("a", "1"), ("b", "3")]).fingerprint()
        );
        assert_ne!(
            a.fingerprint(),
            manifest(&[("a", "1"), ("c", "2")]).fingerprint()
        );
    }

    #[test]
    fn differences_name_changed_missing_and_added_files() {
        let a = manifest(&[("same", "1"), ("changed", "2"), ("missing", "3")]);
        let b = manifest(&[("same", "1"), ("changed", "9"), ("added", "4")]);
        assert_eq!(a.differences(&b), ["changed", "missing", "added"]);
    }
}
