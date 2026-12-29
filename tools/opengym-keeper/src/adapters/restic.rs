//! The snapshot store: restic owns encryption, deduplication and the repository format.
use std::path::{Path, PathBuf};
use std::process::Stdio;
use std::time::Duration;

use anyhow::{Context, Result, bail};
use serde::Deserialize;
use time::{OffsetDateTime, format_description::well_known::Rfc3339};
use tokio::process::Command;

use crate::application::ports::SnapshotStore;
use crate::config::{StoreArgs, read_secret};
use crate::domain::snapshot::{Snapshot, instance_tag};

/// The same on every node, so restic finds the previous snapshot after a move.
const HOST: &str = "opengym";
const REPOSITORY_MISSING: i32 = 10;

#[derive(Debug)]
pub struct Restic {
    bin: PathBuf,
    env: Vec<(&'static str, String)>,
    timeout: Duration,
    instance_id: String,
}

#[derive(Deserialize)]
struct Listed {
    id: String,
    time: String,
    #[serde(default)]
    tags: Vec<String>,
}

#[derive(Deserialize)]
struct Summary {
    message_type: String,
    snapshot_id: Option<String>,
}

struct Output {
    code: Option<i32>,
    stdout: String,
    stderr: String,
}

impl Restic {
    /// The repository and its password file come from restic's own variables (RESTIC_REPOSITORY, RESTIC_PASSWORD_FILE).
    pub fn new(args: &StoreArgs, instance_id: &str) -> Result<Self> {
        let mut env = Vec::new();
        for (name, file) in [
            ("AWS_ACCESS_KEY_ID", &args.s3_access_key_file),
            ("AWS_SECRET_ACCESS_KEY", &args.s3_secret_key_file),
        ] {
            if let Some(file) = file {
                env.push((name, read_secret(file)?));
            }
        }
        Ok(Self {
            bin: args.restic_bin.clone(),
            env,
            timeout: Duration::from_secs(args.store_timeout_seconds),
            instance_id: instance_id.to_string(),
        })
    }

    async fn output(&self, dir: Option<&Path>, args: &[&str]) -> Result<Output> {
        let mut command = Command::new(&self.bin);
        command
            .args(args)
            .envs(self.env.iter().map(|(k, v)| (*k, v.as_str())))
            .stdin(Stdio::null())
            .kill_on_drop(true);
        if let Some(dir) = dir {
            command.current_dir(dir);
        }
        let what = args[0];
        let done = tokio::time::timeout(self.timeout, command.output())
            .await
            .with_context(|| {
                format!(
                    "restic {what} took longer than {} s",
                    self.timeout.as_secs()
                )
            })?
            .with_context(|| format!("cannot start {}", self.bin.display()))?;
        Ok(Output {
            code: done.status.code(),
            stdout: String::from_utf8_lossy(&done.stdout).into_owned(),
            stderr: String::from_utf8_lossy(&done.stderr).trim().to_string(),
        })
    }

    async fn run(&self, dir: Option<&Path>, args: &[&str]) -> Result<String> {
        let done = self.output(dir, args).await?;
        if done.code != Some(0) {
            bail!(
                "restic {} failed (exit {:?}): {}",
                args[0],
                done.code,
                done.stderr
            );
        }
        Ok(done.stdout)
    }
}

impl SnapshotStore for Restic {
    async fn init(&self) -> Result<()> {
        let done = self.output(None, &["cat", "config"]).await?;
        match done.code {
            Some(0) => Ok(()),
            Some(REPOSITORY_MISSING) => self.run(None, &["init"]).await.map(drop),
            code => bail!("restic cat failed (exit {code:?}): {}", done.stderr),
        }
    }

    async fn save(&self, dir: &Path, tags: &[String]) -> Result<String> {
        let tags = tags.join(",");
        // Hard-linking an upload changes its ctime but not its bytes.
        let args = [
            "backup",
            "--json",
            "--quiet",
            "--ignore-ctime",
            "--host",
            HOST,
            "--group-by",
            "host",
            "--tag",
            &tags,
            ".",
        ];
        let out = self.run(Some(dir), &args).await?;
        out.lines()
            .filter_map(|line| serde_json::from_str::<Summary>(line).ok())
            .find(|s| s.message_type == "summary")
            .and_then(|s| s.snapshot_id)
            .context("restic reported success without a snapshot id")
    }

    async fn list(&self) -> Result<Vec<Snapshot>> {
        let tag = instance_tag(&self.instance_id);
        let out = self
            .run(None, &["snapshots", "--no-lock", "--json", "--tag", &tag])
            .await?;
        let listed: Vec<Listed> =
            serde_json::from_str(&out).context("restic's snapshot list cannot be read")?;
        listed
            .into_iter()
            .filter_map(|s| {
                let unix = OffsetDateTime::parse(&s.time, &Rfc3339)
                    .with_context(|| format!("snapshot {} has no readable time", s.id))
                    .map(OffsetDateTime::unix_timestamp);
                match unix {
                    Ok(unix) => Snapshot::from_tags(s.id, unix, &s.tags).map(Ok),
                    Err(e) => Some(Err(e)),
                }
            })
            .collect()
    }

    async fn fetch(&self, id: &str, target: &Path) -> Result<()> {
        let target = target.to_str().context("the target path is not UTF-8")?;
        self.run(
            None,
            &[
                "restore",
                id,
                "--no-lock",
                "--quiet",
                "--verify",
                "--target",
                target,
            ],
        )
        .await
        .map(drop)
    }

    async fn check(&self) -> Result<()> {
        self.run(None, &["check", "--no-lock", "--quiet"])
            .await
            .map(drop)
    }
}
