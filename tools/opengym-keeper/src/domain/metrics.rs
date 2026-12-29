//! Prometheus text of the keeper; the alerts are in stacks/main/configs/prometheus/alert.rules.
use std::fmt::Write;

#[derive(Clone, Debug, Default)]
pub struct Metrics {
    pub epoch: u64,
    pub app_up: bool,
    pub data_writable: bool,
    pub damaged: bool,
    pub suspect: bool,
    pub last_attempt_ok: bool,
    pub last_verified_unix: i64,
    pub restore_check_ok: bool,
    pub last_restore_check_unix: i64,
    pub snapshots: u64,
    pub users: u64,
    pub data_bytes: u64,
    pub started_unix: i64,
}

impl Metrics {
    pub fn render(&self) -> String {
        let flag = |b: bool| i64::from(b);
        let rows: [(&str, &str, i64); 13] = [
            (
                "epoch",
                "Generation of the data; a move raises it.",
                self.epoch as i64,
            ),
            ("app_up", "openGym answers.", flag(self.app_up)),
            (
                "data_writable",
                "openGym can write its data directory.",
                flag(self.data_writable),
            ),
            (
                "data_damaged",
                "The last copy found a damaged file.",
                flag(self.damaged),
            ),
            (
                "data_suspect",
                "The last copy found valid files that lost data.",
                flag(self.suspect),
            ),
            (
                "last_copy_ok",
                "The last copy attempt reached the store.",
                flag(self.last_attempt_ok),
            ),
            (
                "last_verified_copy_timestamp_seconds",
                "Last time good data was confirmed in the store; 0 is never.",
                self.last_verified_unix,
            ),
            (
                "restore_check_ok",
                "The last restore check matched every hash.",
                flag(self.restore_check_ok),
            ),
            (
                "last_restore_check_timestamp_seconds",
                "Last successful restore check; 0 is never.",
                self.last_restore_check_unix,
            ),
            (
                "snapshots",
                "Snapshots of this instance in the store.",
                self.snapshots as i64,
            ),
            ("users", "Profiles in the last copy.", self.users as i64),
            (
                "data_bytes",
                "Bytes in the last copy.",
                self.data_bytes as i64,
            ),
            (
                "start_timestamp_seconds",
                "Start of the keeper.",
                self.started_unix,
            ),
        ];
        rows.iter().fold(String::new(), |mut out, (name, help, value)| {
            let _ = writeln!(out, "# HELP opengym_keeper_{name} {help}\n# TYPE opengym_keeper_{name} gauge\nopengym_keeper_{name} {value}");
            out
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn renders_one_sample_per_metric() {
        let text = Metrics {
            epoch: 3,
            damaged: true,
            ..Metrics::default()
        }
        .render();
        assert!(
            text.contains("\nopengym_keeper_epoch 3\n")
                && text.contains("\nopengym_keeper_data_damaged 1\n")
        );
        assert_eq!(text.lines().filter(|l| !l.starts_with('#')).count(), 13);
    }
}
