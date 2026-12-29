//! Commands. `run` is the container's first process; the others are one-off jobs.
use std::process::ExitCode;

use anyhow::{Context, Result, ensure};
use clap::{Args, Parser, Subcommand};
use serde_json::json;
use tokio::sync::watch;

use crate::adapters::http::{AppClient, serve_metrics};
use crate::adapters::marker_file::Guard;
use crate::adapters::restic::Restic;
use crate::application::ports::{SnapshotStore, SystemClock};
use crate::application::restore;
use crate::application::supervisor::{self, Outcome, log};
use crate::config::{RunArgs, StateArgs, StoreArgs};
use crate::domain::metrics::Metrics;
use crate::domain::snapshot::newest_verified;

#[derive(Debug, Parser)]
#[command(version, about)]
pub struct Cli {
    #[command(subcommand)]
    command: Command,
}

#[derive(Debug, Subcommand)]
enum Command {
    /// Guard the volume, run openGym and copy its data.
    Run(Box<RunArgs>),
    /// Container health check: succeeds when openGym answers at all.
    Health {
        #[arg(long, env = "PORT", default_value = "3000")]
        app_port: u16,
    },
    /// Prepare an empty volume for a new instance.
    Init(JobArgs),
    /// Put the newest verified snapshot on this volume as a new generation.
    Restore {
        #[command(flatten)]
        job: JobArgs,
        /// Only accept a copy made after openGym had stopped.
        #[arg(long)]
        only_final: bool,
        /// A given snapshot instead of the newest.
        #[arg(long)]
        snapshot: Option<String>,
    },
    /// Print what the store holds, as JSON.
    Report(JobArgs),
    /// Declare that a suspect state of the data is intended.
    Accept(StateArgs),
}

#[derive(Args, Debug)]
struct JobArgs {
    #[command(flatten)]
    state: StateArgs,
    #[command(flatten)]
    store: StoreArgs,
}

impl JobArgs {
    fn restic(&self) -> Result<Restic> {
        Restic::new(&self.store, &self.state.instance_id)
    }
}

pub async fn run(cli: Cli) -> ExitCode {
    match execute(cli.command).await {
        Ok(outcome) => ExitCode::from(outcome as u8),
        Err(e) => {
            log(&format!("FAILED: {e:#}"));
            ExitCode::FAILURE
        }
    }
}

async fn execute(command: Command) -> Result<Outcome> {
    match command {
        Command::Run(args) => {
            let store = Restic::new(&args.store, &args.state.instance_id)?;
            let (metrics, page) = watch::channel(Metrics::default());
            let server = serve_metrics(args.metrics_addr, page);
            // Without its metrics page the late-copy alert is blind, so a dead page ends the container too.
            tokio::select! {
                outcome = supervisor::run(*args, store, SystemClock, metrics) => return outcome,
                ended = server => ended.context("metrics")?,
            }
            Ok(Outcome::AppEnded)
        }
        Command::Health { app_port } => {
            ensure!(
                AppClient::new(app_port)?.health().await.up,
                "openGym does not answer on port {app_port}"
            );
            Ok(Outcome::Clean)
        }
        Command::Init(job) => {
            restore::init(&job.state, &job.restic()?).await?;
            println!(
                "{}",
                json!({"initialized": job.state.instance_id, "epoch": job.state.epoch})
            );
            Ok(Outcome::Clean)
        }
        Command::Restore {
            job,
            only_final,
            snapshot,
        } => {
            let started = std::time::Instant::now();
            let restored = restore::restore(
                &job.state,
                &job.restic()?,
                &SystemClock,
                only_final,
                snapshot.as_deref(),
            )
            .await?;
            println!(
                "{}",
                json!({"restored": restored, "epoch": job.state.epoch, "milliseconds": started.elapsed().as_millis() as u64})
            );
            Ok(Outcome::Clean)
        }
        Command::Report(job) => {
            let snapshots = job.restic()?.list().await?;
            println!(
                "{}",
                json!({
                    "snapshots": snapshots.len(),
                    "newest_verified": newest_verified(&snapshots, false),
                    "newest_final": newest_verified(&snapshots, true),
                })
            );
            Ok(Outcome::Clean)
        }
        Command::Accept(state) => {
            let guard = Guard::open(state.guard())?;
            ensure!(
                guard
                    .load()?
                    .is_some_and(|m| m.instance_id == state.instance_id),
                "this volume does not belong to {}",
                state.instance_id
            );
            guard.accept_suspect()?;
            log(
                "the next copy accepts the losses that were reported; a further loss or damage is not accepted",
            );
            Ok(Outcome::Clean)
        }
    }
}
