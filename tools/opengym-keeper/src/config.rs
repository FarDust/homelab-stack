//! Typed settings, read once from the environment (or the same names as flags).
use std::path::{Path, PathBuf};
use std::time::Duration;

use clap::Args;

#[derive(Args, Clone, Debug)]
pub struct StateArgs {
    /// The volume root: data/ (openGym's DATA_DIR), guard/ and stage/ live on it.
    #[arg(long, env = "KEEPER_STATE_DIR", default_value = "/state")]
    pub state_dir: PathBuf,
    /// Identity of this openGym instance; every snapshot carries it.
    #[arg(long, env = "KEEPER_INSTANCE_ID")]
    pub instance_id: String,
    /// Generation of the data; a move to another node raises it by one.
    #[arg(long, env = "KEEPER_EPOCH", value_parser = clap::value_parser!(u64).range(1..))]
    pub epoch: u64,
}

impl StateArgs {
    pub fn data(&self) -> PathBuf {
        self.state_dir.join("data")
    }
    pub fn guard(&self) -> PathBuf {
        self.state_dir.join("guard")
    }
    pub fn stage(&self) -> PathBuf {
        self.state_dir.join("stage")
    }
}

#[derive(Args, Clone, Debug)]
pub struct StoreArgs {
    #[arg(
        long,
        env = "KEEPER_RESTIC_BIN",
        default_value = "/usr/local/bin/restic"
    )]
    pub restic_bin: PathBuf,
    #[arg(long, env = "KEEPER_S3_ACCESS_KEY_FILE")]
    pub s3_access_key_file: Option<PathBuf>,
    #[arg(long, env = "KEEPER_S3_SECRET_KEY_FILE")]
    pub s3_secret_key_file: Option<PathBuf>,
    /// Longest time one restic command may take.
    #[arg(long, env = "KEEPER_STORE_TIMEOUT_SECONDS", default_value = "110")]
    pub store_timeout_seconds: u64,
}

#[derive(Args, Clone, Debug)]
pub struct RunArgs {
    #[command(flatten)]
    pub state: StateArgs,
    #[command(flatten)]
    pub store: StoreArgs,
    #[arg(long, env = "PORT", default_value = "3000")]
    pub app_port: u16,
    #[arg(long, env = "KEEPER_OIDC_CLIENT_SECRET_FILE")]
    pub oidc_client_secret_file: PathBuf,
    #[arg(long, env = "KEEPER_METRICS_ADDR", default_value = "0.0.0.0:9464")]
    pub metrics_addr: std::net::SocketAddr,
    /// A change is copied this long after it is first seen.
    #[arg(long, env = "KEEPER_DEBOUNCE_SECONDS", default_value = "60")]
    pub debounce_seconds: u64,
    /// The copy is confirmed at least this often, also without a change.
    #[arg(long, env = "KEEPER_MAX_INTERVAL_SECONDS", default_value = "600", value_parser = clap::value_parser!(u64).range(1..=900))]
    pub max_interval_seconds: u64,
    #[arg(long, env = "KEEPER_RESTORE_CHECK_SECONDS", default_value = "86400")]
    pub restore_check_seconds: u64,
    #[arg(long, env = "KEEPER_POLL_SECONDS", default_value = "5")]
    pub poll_seconds: u64,
    /// The writer started as the only child.
    #[arg(last = true, default_values_t = ["node".to_string(), "server.js".to_string()])]
    pub command: Vec<String>,
}

impl RunArgs {
    pub fn debounce(&self) -> Duration {
        Duration::from_secs(self.debounce_seconds)
    }
    pub fn max_interval(&self) -> Duration {
        Duration::from_secs(self.max_interval_seconds)
    }
    pub fn poll(&self) -> Duration {
        Duration::from_secs(self.poll_seconds.max(1))
    }
}

/// A secret file's value, without the trailing line break. The path is named in the error, never the value.
pub fn read_secret(path: &Path) -> anyhow::Result<String> {
    let text = std::fs::read_to_string(path)
        .map_err(|e| anyhow::anyhow!("cannot read secret file {}: {e}", path.display()))?;
    let value = text.trim_end_matches(['\r', '\n']).to_string();
    anyhow::ensure!(!value.is_empty(), "secret file {} is empty", path.display());
    Ok(value)
}
