//! Command line and composition root: the only place that builds the real filesystem, clock, host and store.

mod args;
mod text;

use std::io::{Read, Write};
use std::process::ExitCode;

use clap::Parser;

use crate::adapters::platform::{
    LocalHost, LocalTree, SystemClock, lower_priority, os_bytes, restrict_new_files,
};
use crate::adapters::store::{Store, StoreError};
use crate::application::budget::StopReason;
use crate::application::ports::Clock;
use crate::application::query;
use crate::application::scan::{Outcome, ScanError, Scanner};
use crate::contract::{
    Answer, DockerSizesAnswer, DockerSizesInput, Document, ErrorAnswer, ErrorCode, PathName,
    RunningScan, SCHEMA_VERSION, ScanAnswer, Status, StoppedBy, schema,
};
use crate::domain::paths::normalize;
use args::{Args, Budget, Command, DockerCommand, PathArgs};

const SECOND: i64 = 1_000_000_000;

#[derive(Debug, thiserror::Error)]
enum CliError {
    #[error(transparent)]
    Scan(#[from] ScanError),
    #[error("{0}")]
    Input(String),
}

impl From<StoreError> for CliError {
    fn from(error: StoreError) -> Self {
        Self::Scan(error.into())
    }
}

impl CliError {
    fn code(&self) -> ErrorCode {
        match self {
            Self::Input(_) => ErrorCode::InvalidInput,
            Self::Scan(error) => match error {
                ScanError::NotADirectory(_) => ErrorCode::NotADirectory,
                ScanError::Denied(_) => ErrorCode::PermissionDenied,
                ScanError::OtherFilesystem(_) => ErrorCode::OtherFilesystem,
                ScanError::FilesystemChanged { .. } | ScanError::FilesystemLost(_) => {
                    ErrorCode::FilesystemChanged
                }
                ScanError::NotIndexed(_) => ErrorCode::NotIndexed,
                ScanError::Io(_) => ErrorCode::Filesystem,
                ScanError::Store(StoreError::Missing(_)) => ErrorCode::NoIndex,
                ScanError::Store(_) | ScanError::LostRoot | ScanError::Report(_) => {
                    ErrorCode::IndexUnusable
                }
            },
        }
    }
}

pub fn main() -> ExitCode {
    let args = Args::parse();
    let clock = SystemClock::default();
    if matches!(args.command, Command::Schema) {
        return print(&pretty(&schema()), 0);
    }
    let (status, answer) = run(&args, &clock).unwrap_or_else(|error| {
        let answer = ErrorAnswer {
            code: error.code(),
            message: error.to_string(),
        };
        (Status::Error, Answer::Error(answer))
    });
    let document = Document {
        schema_version: SCHEMA_VERSION.to_owned(),
        tool_version: env!("CARGO_PKG_VERSION").to_owned(),
        generated_at: clock.now_ns() / SECOND,
        status,
        exit_code: status.exit_code(),
        answer,
    };
    let output = if args.json {
        pretty(&document)
    } else {
        text::render(&document)
    };
    print(&output, document.exit_code)
}

fn pretty(value: &impl serde::Serialize) -> String {
    serde_json::to_string_pretty(value).expect("the answer types have string keys only")
}

/// A reader that closes the pipe early must not turn into a success.
fn print(output: &str, exit_code: u8) -> ExitCode {
    match writeln!(std::io::stdout(), "{output}") {
        Ok(()) => ExitCode::from(exit_code),
        Err(_) => ExitCode::from(Status::Error.exit_code()),
    }
}

fn path_of(args: &PathArgs) -> Result<Option<Vec<u8>>, CliError> {
    let raw = match (&args.path, &args.path_base64) {
        (Some(path), _) => os_bytes(path),
        (None, Some(text)) => PathName::decode(text)
            .ok_or_else(|| CliError::Input("--path-base64 is not standard base64".to_owned()))?,
        (None, None) => return Ok(None),
    };
    clean(&raw).map(Some)
}

fn clean(raw: &[u8]) -> Result<Vec<u8>, CliError> {
    normalize(raw)
        .ok_or_else(|| CliError::Input("a path must be absolute and without `..`".to_owned()))
}

fn run(args: &Args, clock: &SystemClock) -> Result<(Status, Answer), CliError> {
    let now_ns = clock.now_ns();
    match &args.command {
        Command::Scan {
            root,
            reverify_percent,
            accept_new_filesystem,
            budget,
        } => {
            let root = clean(&os_bytes(root))?;
            let (status, answer) = scan(
                args,
                clock,
                budget,
                &root,
                &Mode::Scan {
                    reverify_percent: *reverify_percent,
                    accept_new_filesystem: *accept_new_filesystem,
                },
            )?;
            Ok((status, Answer::Scan(answer)))
        }
        Command::Refresh { path, budget } => {
            let path = path_of(path)?
                .ok_or_else(|| CliError::Input("--path or --path-base64 is required".to_owned()))?;
            let (status, answer) = scan(args, clock, budget, &path, &Mode::Refresh)?;
            Ok((status, Answer::Refresh(answer)))
        }
        Command::Query {
            path,
            selection,
            max_age,
        } => {
            let store = Store::open_read_only(&args.db)?;
            let max_age = max_age.into();
            let (status, answer) = match path_of(path)? {
                Some(path) => query::query(&store, &path, &selection.into(), &max_age, now_ns)?,
                None => query::roots(&store, &max_age, now_ns)?,
            };
            Ok((status, Answer::Query(answer)))
        }
        Command::Export { max_age } => {
            let store = Store::open_read_only(&args.db)?;
            let (status, answer) = query::export(&store, &LocalHost, &max_age.into(), now_ns)?;
            Ok((status, Answer::Export(answer)))
        }
        Command::DockerSizes { command } => docker_sizes(args, command, now_ns),
        Command::Schema => unreachable!("answered before"),
    }
}

enum Mode {
    Scan {
        reverify_percent: f64,
        accept_new_filesystem: bool,
    },
    Refresh,
}

fn scan(
    args: &Args,
    clock: &SystemClock,
    budget: &Budget,
    path: &[u8],
    mode: &Mode,
) -> Result<(Status, ScanAnswer), CliError> {
    lower_priority().map_err(ScanError::from)?;
    restrict_new_files();
    let (is_root, reverify_percent, accept_new_filesystem) = match *mode {
        Mode::Scan {
            reverify_percent,
            accept_new_filesystem,
        } => (true, reverify_percent, accept_new_filesystem),
        Mode::Refresh => (false, 0.0, false),
    };
    let mut store = if is_root {
        Store::open(&args.db)?
    } else {
        // A refresh needs an index; it does not start one.
        drop(Store::open_read_only(&args.db)?);
        Store::open(&args.db)?
    };
    let mut scanner = Scanner {
        reader: &LocalTree,
        clock,
        host: &LocalHost,
        store: &mut store,
        limits: budget.into(),
        reverify_percent,
        accept_new_filesystem,
    };
    let outcome = if is_root {
        scanner.scan(path)?
    } else {
        scanner.refresh(path)?
    };
    match outcome {
        Outcome::AlreadyRunning { pid, started_at_ns } => Ok((
            Status::AlreadyRunning,
            ScanAnswer {
                tree: None,
                stopped_by: None,
                unvisited_directories: 0,
                skipped_filesystems: Vec::new(),
                counters: None,
                running: Some(RunningScan {
                    pid,
                    started_at: started_at_ns / SECOND,
                }),
            },
        )),
        Outcome::Finished(result) => Ok((
            query::scan_status(&result),
            ScanAnswer {
                tree: Some(query::one(&store, path, clock.now_ns())?),
                stopped_by: result.stopped.map(|reason| match reason {
                    StopReason::TimeBudget => StoppedBy::TimeBudget,
                    StopReason::CallBudget => StoppedBy::CallBudget,
                }),
                unvisited_directories: result.unvisited,
                skipped_filesystems: query::skipped(&store, path)?,
                counters: Some(result.counters),
                running: None,
            },
        )),
    }
}

fn docker_sizes(
    args: &Args,
    command: &DockerCommand,
    now_ns: i64,
) -> Result<(Status, Answer), CliError> {
    let store = match command {
        DockerCommand::Put => {
            let mut text = String::new();
            std::io::stdin()
                .read_to_string(&mut text)
                .map_err(ScanError::from)?;
            let input: DockerSizesInput = serde_json::from_str(&text)
                .map_err(|error| CliError::Input(format!("standard input: {error}")))?;
            restrict_new_files();
            let mut store = Store::open(&args.db)?;
            store.replace_docker_sizes(&input.sizes, input.observed_at)?;
            store
        }
        DockerCommand::List => Store::open_read_only(&args.db)?,
    };
    let (sizes, observed_at) = store.docker_sizes()?;
    let answer = DockerSizesAnswer {
        observed_at,
        age_seconds: observed_at.map(|time| (now_ns / SECOND - time).max(0)),
        sizes,
    };
    Ok((Status::Complete, Answer::DockerSizes(answer)))
}
