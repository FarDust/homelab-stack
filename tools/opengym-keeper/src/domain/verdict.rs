//! Whether a copy of openGym's files is good, looks wrong, or is damaged.
use std::collections::BTreeMap;

use serde_json::Value;

use super::loss::Loss;
use super::manifest::Manifest;
use super::marker::{Baseline, StateSize};

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Verdict {
    Verified,
    Suspect,
    Damaged,
}

impl Verdict {
    pub fn tag(self) -> &'static str {
        match self {
            Verdict::Verified => "verified",
            Verdict::Suspect => "suspect",
            Verdict::Damaged => "damaged",
        }
    }
}

#[derive(Clone, Debug)]
pub struct Judgement {
    pub verdict: Verdict,
    pub reasons: Vec<String>,
    /// The losses that make it suspect; an operator accepts these.
    pub losses: Vec<Loss>,
    /// What the next copy is compared with, if this one is accepted.
    pub baseline: Baseline,
}

/// Files whose content decides the verdict; everything else is judged by name and hash alone.
pub fn needs_content(path: &str) -> bool {
    path == "secret"
        || path == "db.json.bak"
        || (path.ends_with(".json") && !path.contains(".unreadable-"))
}

fn is_unreadable_copy(path: &str) -> bool {
    path.starts_with("db.json.unreadable-")
}

/// `uploads/<profile>/<sha256>.<ext>`: openGym names a stored file by the hash of its bytes.
fn upload_hash(path: &str) -> Option<&str> {
    let mut parts = path.strip_prefix("uploads/")?.split('/');
    let name = parts.nth(1)?;
    let stem = name.split('.').next()?;
    (parts.next().is_none() && stem.len() == 64 && stem.bytes().all(|b| b.is_ascii_hexdigit()))
        .then_some(stem)
}

/// Compares every profile's workouts with the last good copy. A deleted profile also loses its file, on purpose or not.
fn state_losses(
    manifest: &Manifest,
    now: &BTreeMap<String, StateSize>,
    before: &BTreeMap<String, StateSize>,
) -> Vec<(Loss, String)> {
    let mut out = Vec::new();
    for (path, old) in before {
        let Some(new) = now.get(path) else {
            if manifest.files.contains_key(path) {
                continue; // it is there but damaged, which is already reported
            }
            out.push((
                Loss::new(path, 0),
                format!(
                    "{path} is missing, it had {} workouts in {} bytes",
                    old.workouts, old.bytes
                ),
            ));
            continue;
        };
        if new.bytes < old.bytes / 2 {
            out.push((
                Loss::new(path, new.bytes),
                format!("{path} shrank from {} to {} bytes", old.bytes, new.bytes),
            ));
        }
        if new.workouts < old.workouts / 2 {
            out.push((
                Loss::new(format!("{path} workouts"), new.workouts),
                format!(
                    "{path} lists {} workouts, it had {}",
                    new.workouts, old.workouts
                ),
            ));
        }
    }
    out
}

pub fn judge(
    manifest: &Manifest,
    contents: &BTreeMap<String, Vec<u8>>,
    previous: &Baseline,
) -> Judgement {
    let mut damaged = Vec::new();
    let mut suspect: Vec<(Loss, String)> = Vec::new();
    let mut baseline = Baseline {
        accepted_unreadable: manifest
            .files
            .keys()
            .filter(|p| is_unreadable_copy(p))
            .cloned()
            .collect(),
        ..Baseline::default()
    };

    for (path, bytes) in contents.iter().filter(|(p, _)| *p != "secret") {
        match serde_json::from_slice::<Value>(bytes) {
            Err(e) => damaged.push(format!(
                "{path} is not valid JSON (line {}, column {})",
                e.line(),
                e.column()
            )),
            Ok(v) if path.starts_with("state-") && !v.is_object() => {
                damaged.push(format!("{path} is not an object"))
            }
            Ok(v) if path.starts_with("state-") => {
                let workouts = v.get("workouts").and_then(Value::as_array);
                baseline.states.insert(
                    path.clone(),
                    StateSize {
                        bytes: bytes.len() as u64,
                        workouts: workouts.map_or(0, |list| list.len() as u64),
                    },
                );
            }
            Ok(v) if path == "db.json" => match v.get("users").and_then(Value::as_array) {
                Some(users) => {
                    baseline.users = users.len() as u64;
                    baseline.db_bytes = bytes.len() as u64;
                }
                None => damaged.push("db.json has no list of users".into()),
            },
            Ok(_) => {}
        }
    }
    if previous.users > 0 && !manifest.files.contains_key("db.json") {
        damaged.push("db.json is missing".into());
    }

    match (contents.get("secret"), manifest.files.get("secret")) {
        (Some(bytes), Some(entry)) => {
            let text = String::from_utf8_lossy(bytes);
            let text = text.trim();
            if text.len() != 64 || !text.bytes().all(|b| b.is_ascii_hexdigit()) {
                damaged.push("secret is not 64 hexadecimal characters".into());
            }
            if previous
                .secret_sha256
                .as_ref()
                .is_some_and(|old| *old != entry.sha256)
            {
                suspect.push((
                    Loss::new(format!("secret {}", entry.sha256), 0),
                    "secret changed: every session ends and sealed settings cannot be opened"
                        .into(),
                ));
            }
            baseline.secret_sha256 = Some(entry.sha256.clone());
        }
        _ if previous.secret_sha256.is_some() => damaged.push("secret is missing".into()),
        _ => {}
    }

    for (path, entry) in &manifest.files {
        if upload_hash(path).is_some_and(|name| !name.eq_ignore_ascii_case(&entry.sha256)) {
            damaged.push(format!("{path} does not match the hash in its name"));
        }
    }

    if baseline.users < previous.users {
        suspect.push((
            Loss::new("profiles", baseline.users),
            format!(
                "db.json lists {} profiles, it had {}",
                baseline.users, previous.users
            ),
        ));
    } else if baseline.db_bytes < previous.db_bytes / 2 {
        suspect.push((
            Loss::new("db.json", baseline.db_bytes),
            format!(
                "db.json shrank from {} to {} bytes",
                previous.db_bytes, baseline.db_bytes
            ),
        ));
    }
    suspect.extend(state_losses(manifest, &baseline.states, &previous.states));
    for path in &baseline.accepted_unreadable {
        if !previous.accepted_unreadable.contains(path) {
            suspect.push((
                Loss::new(path, 0),
                format!("openGym found db.json unreadable and kept {path}"),
            ));
        }
    }

    let verdict = match (damaged.is_empty(), suspect.is_empty()) {
        (false, _) => Verdict::Damaged,
        (true, false) => Verdict::Suspect,
        (true, true) => Verdict::Verified,
    };
    let (losses, reported): (Vec<_>, Vec<_>) = suspect.into_iter().unzip();
    damaged.extend(reported);
    Judgement {
        verdict,
        reasons: damaged,
        losses,
        baseline,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::domain::manifest::FileEntry;
    use sha2::{Digest, Sha256};

    fn judged(files: &[(&str, &[u8])], previous: &Baseline) -> Judgement {
        let mut manifest = Manifest::default();
        let mut contents = BTreeMap::new();
        for (path, bytes) in files {
            let sha256 = hex::encode(Sha256::digest(bytes));
            manifest.files.insert(
                path.to_string(),
                FileEntry {
                    size: bytes.len() as u64,
                    sha256,
                },
            );
            if needs_content(path) {
                contents.insert(path.to_string(), bytes.to_vec());
            }
        }
        judge(&manifest, &contents, previous)
    }

    const SECRET: &[u8] = b"0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef";
    const DB: &[u8] = br#"{"users":[{"id":"u1","name":"Invented Lifter"}],"creds":[]}"#;

    fn good() -> Baseline {
        judged(&[("db.json", DB), ("secret", SECRET)], &Baseline::default()).baseline
    }

    #[test]
    fn a_new_instance_and_a_used_one_are_verified() {
        assert_eq!(
            judged(&[("secret", SECRET)], &Baseline::default()).verdict,
            Verdict::Verified
        );
        let used = judged(
            &[
                ("db.json", DB),
                ("secret", SECRET),
                ("state-u1.json", b"{}"),
            ],
            &good(),
        );
        assert_eq!(used.verdict, Verdict::Verified, "{:?}", used.reasons);
        assert_eq!(used.baseline.users, 1);
    }

    #[test]
    fn damage_is_found_in_every_kind_of_file() {
        let cases: [&[(&str, &[u8])]; 7] = [
            &[("db.json", b"{\"users\":["), ("secret", SECRET)],
            &[("db.json", b"{}"), ("secret", SECRET)],
            &[("secret", SECRET)],
            &[("db.json", DB)],
            &[("db.json", DB), ("secret", b"short")],
            &[
                ("db.json", DB),
                ("secret", SECRET),
                ("state-u1.json", b"\0\0\0"),
            ],
            &[
                ("db.json", DB),
                ("secret", SECRET),
                (
                    "uploads/u1/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.jpg",
                    b"photo",
                ),
            ],
        ];
        for files in cases {
            assert_eq!(
                judged(files, &good()).verdict,
                Verdict::Damaged,
                "{:?}",
                files[0].0
            );
        }
    }

    #[test]
    fn an_upload_that_matches_its_name_is_good() {
        let name = format!("uploads/u1/{}.jpg", hex::encode(Sha256::digest(b"photo")));
        let files: [(&str, &[u8]); 4] = [
            ("db.json", DB),
            ("secret", SECRET),
            (&name, b"photo"),
            ("uploads/u1/.gc.json", b"{}"),
        ];
        assert_eq!(judged(&files, &good()).verdict, Verdict::Verified);
    }

    #[test]
    fn valid_files_that_lost_data_are_suspect() {
        let other_secret = [b'a'; 64];
        let mut large = good();
        large.db_bytes = 10_000;
        type Files<'a> = &'a [(&'a str, &'a [u8])];
        let mut two_profiles = good();
        two_profiles.users = 2;
        let cases: [(Files, Baseline); 5] = [
            (&[("db.json", DB), ("secret", SECRET)], two_profiles),
            (
                &[("db.json", br#"{"users":[]}"#), ("secret", SECRET)],
                good(),
            ),
            (&[("db.json", DB), ("secret", &other_secret)], good()),
            (&[("db.json", DB), ("secret", SECRET)], large),
            (
                &[
                    ("db.json", DB),
                    ("secret", SECRET),
                    ("db.json.unreadable-1", b"{"),
                ],
                good(),
            ),
        ];
        for (files, previous) in cases {
            let j = judged(files, &previous);
            assert_eq!(j.verdict, Verdict::Suspect, "{:?}", j.reasons);
            // Accepting it makes the same files good from then on.
            assert_eq!(judged(files, &j.baseline).verdict, Verdict::Verified);
        }
    }

    const STATE: &[u8] = br#"{"workouts":[{"id":"w1"},{"id":"w2"},{"id":"w3"},{"id":"w4"}],"routines":[],"unit":"kg"}"#;

    /// The state of one profile after a copy in which it had four workouts.
    fn after_workouts(state: Option<&[u8]>) -> Judgement {
        let base = [("db.json", DB), ("secret", SECRET)];
        let with = |s| [&base[..], &[("state-u1.json", s)]].concat();
        let before = judged(&with(STATE), &good()).baseline;
        match state {
            Some(bytes) => judged(&with(bytes), &before),
            None => judged(&base, &before),
        }
    }

    #[test]
    fn lost_workouts_are_suspect_although_every_file_is_valid() {
        let same_size = format!(
            r#"{{"workouts":[{{"id":"w1"}}],"notes":"{}"}}"#,
            "x".repeat(80)
        );
        let cases: [(Option<&[u8]>, &str); 4] = [
            (None, "state-u1.json is missing, it had 4 workouts"),
            (Some(b"{}"), "state-u1.json shrank from"),
            (Some(b"{}"), "lists 0 workouts, it had 4"),
            (Some(same_size.as_bytes()), "lists 1 workouts, it had 4"),
        ];
        for (state, reason) in cases {
            let j = after_workouts(state);
            assert_eq!(j.verdict, Verdict::Suspect, "{:?}", j.reasons);
            assert!(
                j.reasons.iter().any(|r| r.contains(reason)),
                "{:?}",
                j.reasons
            );
            assert!(!j.losses.is_empty());
        }
    }

    #[test]
    fn a_workout_more_or_less_is_normal_use() {
        for state in [
            STATE,
            br#"{"workouts":[{"id":"w1"},{"id":"w2"},{"id":"w3"}],"routines":[],"unit":"kg"}"#,
        ] {
            let j = after_workouts(Some(state));
            assert_eq!(j.verdict, Verdict::Verified, "{:?}", j.reasons);
        }
    }

    #[test]
    fn a_deleted_profile_takes_its_workouts_and_both_are_reported() {
        let before = judged(
            &[
                ("db.json", DB),
                ("secret", SECRET),
                ("state-u1.json", STATE),
            ],
            &good(),
        );
        let j = judged(
            &[("db.json", br#"{"users":[]}"#), ("secret", SECRET)],
            &before.baseline,
        );
        assert_eq!(j.verdict, Verdict::Suspect);
        assert_eq!(
            j.losses,
            [Loss::new("profiles", 0), Loss::new("state-u1.json", 0)]
        );
    }

    #[test]
    fn reasons_never_quote_file_content() {
        let j = judged(
            &[
                ("db.json", b"{\"users\": private-name"),
                ("secret", b"leak"),
            ],
            &good(),
        );
        assert!(
            j.reasons
                .iter()
                .all(|r| !r.contains("private-name") && !r.contains("leak")),
            "{:?}",
            j.reasons
        );
    }
}
