//! Runs openGym as the only child, copies its data, and makes the last copy after it has exited.
use std::process::Stdio;
use std::time::Duration;

use anyhow::{Context, Result};
use nix::sys::signal::{Signal, kill};
use nix::unistd::Pid;
use tokio::process::{Child, Command};
use tokio::signal::unix::{SignalKind, signal};
use tokio::sync::watch;
use tokio::time::{Instant, sleep, timeout};

use super::copier::{Copier, CopyReport};
use super::ports::{Clock, SnapshotStore};
use crate::adapters::files::{self, Scan};
use crate::adapters::http::AppClient;
use crate::adapters::marker_file::Guard;
use crate::config::{RunArgs, read_secret};
use crate::domain::exposure::open_doors;
use crate::domain::marker::{VolumeFacts, may_start};
use crate::domain::metrics::Metrics;
use crate::domain::verdict::Verdict;

/// The container's exit code tells the move command and the operator what happened.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Outcome {
    /// Stopped on request, and the last copy is good and in the store.
    Clean = 0,
    /// openGym ended by itself.
    AppEnded = 70,
    /// Stopped, but the last copy is not good or did not reach the store.
    FinalCopyFailed = 75,
    /// Another volume holds a newer generation.
    Superseded = 76,
    /// The start guard or the check of the sign-in settings refused.
    Refused = 78,
}

/// openGym itself cuts open requests after 5 s.
const APP_STOP_GRACE: Duration = Duration::from_secs(15);
/// A store that is down must not keep openGym down; the first copy looks for a newer epoch again.
const START_LIST_LIMIT: Duration = Duration::from_secs(20);
const APP_START_LIMIT: Duration = Duration::from_secs(90);
const FINAL_COPY_LIMIT: Duration = Duration::from_secs(120);
const RETRY_AFTER_FAILURE: Duration = Duration::from_secs(60);
const FIRST_RESTORE_CHECK_DELAY: Duration = Duration::from_secs(120);

enum Ending {
    Requested,
    AppEnded(String),
    Superseded(u64),
}

struct Watch<S, C> {
    args: RunArgs,
    copier: Copier<S, C>,
    app: AppClient,
    metrics: watch::Sender<Metrics>,
    copied: Option<Scan>,
    changed_at: Option<Instant>,
    /// When the next copy is due even without a change.
    due_at: Instant,
    restore_check_at: Instant,
}

pub async fn run<S: SnapshotStore, C: Clock>(
    args: RunArgs,
    store: S,
    clock: C,
    metrics: watch::Sender<Metrics>,
) -> Result<Outcome> {
    let mut stop_signal = signal(SignalKind::terminate())?;
    let mut interrupt = signal(SignalKind::interrupt())?;
    let guard = Guard::open(args.state.guard())?;
    let _lock = guard.lock()?;
    let marker = guard.load()?;
    let data = args.state.data();
    let facts = VolumeFacts {
        db_exists: data.join("db.json").is_file(),
        secret_exists: data.join("secret").is_file(),
    };
    let listed = tokio::select! {
        biased;
        _ = stop_signal.recv() => return stopped_before_start(),
        _ = interrupt.recv() => return stopped_before_start(),
        listed = timeout(START_LIST_LIMIT, store.list()) => {
            listed.unwrap_or_else(|_| Err(anyhow::anyhow!("no answer in time")))
        }
    };
    let remote_epoch = match listed {
        Ok(snapshots) => snapshots.iter().map(|s| s.epoch).max(),
        Err(e) => {
            log(&format!(
                "the store cannot be read, starting on local evidence only: {e:#}"
            ));
            None
        }
    };
    if let Err(refusal) = may_start(
        marker.as_ref(),
        &args.state.instance_id,
        args.state.epoch,
        facts,
        remote_epoch,
    ) {
        log(&format!("REFUSED: {refusal}"));
        return Ok(Outcome::Refused);
    }
    let marker = marker.context("the start guard accepted a volume without a marker")?;
    let started = clock.unix();
    metrics.send_modify(|m| {
        m.epoch = marker.epoch;
        m.last_verified_unix = marker.last_verified_unix.unwrap_or(0);
        m.last_restore_check_unix = marker.last_restore_check_unix.unwrap_or(0);
        m.restore_check_ok = true;
        m.started_unix = started;
    });
    let check_age = Duration::from_secs(
        marker
            .last_restore_check_unix
            .map_or(u64::MAX, |t| started.saturating_sub(t).max(0) as u64),
    );
    let until_check = Duration::from_secs(args.restore_check_seconds)
        .saturating_sub(check_age)
        .max(FIRST_RESTORE_CHECK_DELAY);

    let mut child = start_app(&args)?;
    let now = Instant::now();
    let mut watch = Watch {
        app: AppClient::new(args.app_port)?,
        copier: Copier::new(store, clock, guard, marker, args.state.clone()),
        args,
        metrics,
        copied: None,
        changed_at: None,
        due_at: now,
        restore_check_at: now + until_check,
    };

    // Until the sign-in settings are proved, nothing else is done; the route answers, but sign-up may not be closed.
    let refused = tokio::select! {
        _ = stop_signal.recv() => None,
        _ = interrupt.recv() => None,
        status = child.wait() => {
            log(&format!("openGym ended while starting: {}", status?));
            return Ok(Outcome::AppEnded);
        }
        checked = watch.prove_sign_up_is_closed() => Some(checked),
    };
    match refused {
        Some(Err(e)) => {
            stop_app(&mut child).await?;
            log(&format!("REFUSED: {e:#}"));
            return Ok(Outcome::Refused);
        }
        None => return watch.finish(&mut child, Ending::Requested).await,
        Some(Ok(())) => log("openGym is running; sign-in is OIDC only, by invite, without guests"),
    }

    let ending = loop {
        tokio::select! {
            biased;
            _ = stop_signal.recv() => break Ending::Requested,
            _ = interrupt.recv() => break Ending::Requested,
            status = child.wait() => break Ending::AppEnded(status?.to_string()),
            // Dropped when a signal arrives: a copy that is cut short leaves no snapshot and no new marker.
            newer = watch.round() => if let Some(epoch) = newer { break Ending::Superseded(epoch) },
        }
    };
    watch.finish(&mut child, ending).await
}

/// openGym never ran, so the data are as the last run left them, but no new last copy exists.
fn stopped_before_start() -> Result<Outcome> {
    log("stopped before openGym started; no copy was made");
    Ok(Outcome::FinalCopyFailed)
}

fn start_app(args: &RunArgs) -> Result<Child> {
    let (program, rest) = args.command.split_first().context("no command to run")?;
    let mut command = Command::new(program);
    command
        .args(rest)
        .stdin(Stdio::null())
        .env("DATA_DIR", args.state.data())
        .env(
            "OIDC_CLIENT_SECRET",
            read_secret(&args.oidc_client_secret_file)?,
        );
    // The application gets none of the backup settings.
    for (name, _) in
        std::env::vars().filter(|(n, _)| n.starts_with("KEEPER_") || n.starts_with("RESTIC_"))
    {
        command.env_remove(name);
    }
    command
        .spawn()
        .with_context(|| format!("cannot start {program}"))
}

async fn stop_app(child: &mut Child) -> Result<()> {
    if let Some(pid) = child.id() {
        let _ = kill(Pid::from_raw(pid as i32), Signal::SIGTERM);
        if timeout(APP_STOP_GRACE, child.wait()).await.is_err() {
            log("openGym did not stop in time and is killed");
            child.kill().await?;
        }
    }
    Ok(())
}

impl<S: SnapshotStore, C: Clock> Watch<S, C> {
    async fn prove_sign_up_is_closed(&self) -> Result<()> {
        let limit = Instant::now() + APP_START_LIMIT;
        while !self.app.health().await.up {
            anyhow::ensure!(
                Instant::now() < limit,
                "openGym did not answer within {} s",
                APP_START_LIMIT.as_secs()
            );
            sleep(Duration::from_millis(500)).await;
        }
        let doors = open_doors(&self.app.public_config().await?);
        anyhow::ensure!(
            doors.is_empty(),
            "sign-up is not closed: {}",
            doors.join(", ")
        );
        Ok(())
    }

    /// One poll. Returns the newer epoch when this volume has been replaced.
    async fn round(&mut self) -> Option<u64> {
        let health = self.app.health().await;
        self.metrics
            .send_modify(|m| (m.app_up, m.data_writable) = (health.up, health.writable));
        if self.changed_at.is_none()
            && self.copied.is_some()
            && files::scan(&self.args.state.data()).ok() != self.copied
        {
            self.changed_at = Some(Instant::now());
        }
        let now = Instant::now();
        // First, because copies can be due at every poll; a failed check waits for an hour.
        if now >= self.restore_check_at {
            self.restore_check().await;
        } else if now >= self.due_at
            || self
                .changed_at
                .is_some_and(|t| now >= t + self.args.debounce())
        {
            match self.copy(false).await {
                Ok(report) => {
                    self.due_at = Instant::now() + self.args.max_interval();
                    if let Some(epoch) = report.superseded_by {
                        return Some(epoch);
                    }
                }
                Err(()) => {
                    self.due_at = Instant::now() + RETRY_AFTER_FAILURE.min(self.args.max_interval())
                }
            }
            self.changed_at = None;
        }
        sleep(self.args.poll()).await;
        None
    }

    async fn copy(&mut self, is_final: bool) -> Result<CopyReport, ()> {
        match self.copier.copy(is_final).await {
            Ok(report) => {
                let verified = self.copier.marker.last_verified_unix.unwrap_or(0);
                self.metrics.send_modify(|m| {
                    m.last_attempt_ok = true;
                    m.damaged = report.verdict == Verdict::Damaged;
                    m.suspect = report.verdict == Verdict::Suspect;
                    m.last_verified_unix = verified;
                    m.snapshots = report.snapshots.len() as u64;
                    m.users = report.users;
                    m.data_bytes = report.bytes;
                });
                if let Some(id) = &report.new_snapshot {
                    log(&format!(
                        "snapshot {} {}{}",
                        &id[..id.len().min(8)],
                        report.verdict.tag(),
                        if is_final { " final" } else { "" }
                    ));
                }
                for reason in &report.reasons {
                    log(&format!("{}: {reason}", report.verdict.tag()));
                }
                self.copied = Some(report.scan.clone());
                Ok(report)
            }
            Err(e) => {
                self.metrics.send_modify(|m| m.last_attempt_ok = false);
                log(&format!("copy failed: {e:#}"));
                Err(())
            }
        }
    }

    async fn restore_check(&mut self) {
        let every = Duration::from_secs(self.args.restore_check_seconds);
        match self.copier.restore_check().await {
            Ok(snapshot) => {
                let at = self.copier.marker.last_restore_check_unix.unwrap_or(0);
                self.metrics
                    .send_modify(|m| (m.restore_check_ok, m.last_restore_check_unix) = (true, at));
                self.restore_check_at = Instant::now() + every;
                log(&format!(
                    "restore check of snapshot {} matched every hash",
                    &snapshot.id[..snapshot.id.len().min(8)]
                ));
            }
            Err(e) => {
                self.metrics.send_modify(|m| m.restore_check_ok = false);
                self.restore_check_at = Instant::now() + every.min(Duration::from_secs(3600));
                log(&format!("restore check failed: {e:#}"));
            }
        }
    }

    async fn finish(mut self, child: &mut Child, ending: Ending) -> Result<Outcome> {
        stop_app(child).await?;
        match &ending {
            Ending::Requested => log("openGym has stopped; making the last copy"),
            Ending::AppEnded(status) => log(&format!(
                "openGym ended by itself ({status}); making the last copy"
            )),
            Ending::Superseded(epoch) => log(&format!(
                "the store holds epoch {epoch}: this volume was replaced, openGym is stopped"
            )),
        }
        let limit = Instant::now() + FINAL_COPY_LIMIT;
        let good = loop {
            match timeout(
                limit.saturating_duration_since(Instant::now()),
                self.copy(true),
            )
            .await
            {
                Ok(Ok(report)) => break report.verdict == Verdict::Verified,
                Ok(Err(())) if Instant::now() + Duration::from_secs(5) < limit => {
                    sleep(Duration::from_secs(5)).await
                }
                _ => break false,
            }
        };
        Ok(match (ending, good) {
            (Ending::Superseded(_), _) => Outcome::Superseded,
            (_, false) => Outcome::FinalCopyFailed,
            (Ending::AppEnded(_), true) => Outcome::AppEnded,
            (Ending::Requested, true) => Outcome::Clean,
        })
    }
}

pub fn log(message: &str) {
    eprintln!("opengym-keeper: {message}");
}
