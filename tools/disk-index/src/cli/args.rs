use std::ffi::OsString;
use std::path::PathBuf;

use clap::{Args as ClapArgs, Parser, Subcommand};

use crate::application::budget::Limits;
use crate::application::query::{MaxAge, Selection};

/// One bounded filesystem scan and a persistent index for disk cleaners.
///
/// Exit codes: 0 complete, 1 error, 2 wrong command line, 10 partial, 11 stale, 12 another scan is running.
#[derive(Debug, Parser)]
#[command(version)]
pub struct Args {
    /// Index file. One per host: the rule of one scan per disk holds within one file.
    #[arg(
        long,
        global = true,
        env = "DISK_INDEX_DB",
        default_value = "/var/lib/disk-index/index.sqlite"
    )]
    pub db: PathBuf,
    /// Print the typed JSON answer instead of text.
    #[arg(long, global = true)]
    pub json: bool,
    #[command(subcommand)]
    pub command: Command,
}

#[derive(Debug, Subcommand)]
pub enum Command {
    /// Bring the index of one filesystem tree up to date, or go on with an unfinished scan.
    Scan {
        /// Top directory. The scan stays on its filesystem and follows no link.
        #[arg(long)]
        root: OsString,
        /// Percent of the known directories to measure again although their times did not change.
        #[arg(long, default_value_t = 5.0)]
        reverify_percent: f64,
        /// Replace what is known about the root when it lies on another filesystem now. Without this the scan fails, because
        /// a disk that is not mounted looks the same.
        #[arg(long)]
        accept_new_filesystem: bool,
        #[command(flatten)]
        budget: Budget,
    },
    /// Measure every directory and file of one tree again.
    Refresh {
        #[command(flatten)]
        path: PathArgs,
        #[command(flatten)]
        budget: Budget,
    },
    /// Answer from the index, without reading the filesystem.
    Query {
        #[command(flatten)]
        path: PathArgs,
        #[command(flatten)]
        selection: SelectionArgs,
        #[command(flatten)]
        max_age: MaxAgeArgs,
    },
    /// One summary per indexed root, for a database of hosts.
    Export {
        #[command(flatten)]
        max_age: MaxAgeArgs,
    },
    /// Sizes that a caller took from the Docker API.
    DockerSizes {
        #[command(subcommand)]
        command: DockerCommand,
    },
    /// Print the JSON Schema of the answers.
    Schema,
}

#[derive(Debug, Subcommand)]
pub enum DockerCommand {
    /// Replace the stored sizes with the JSON document on standard input.
    Put,
    List,
}

#[derive(Debug, ClapArgs)]
#[group(multiple = false)]
pub struct PathArgs {
    #[arg(long)]
    pub path: Option<OsString>,
    /// The path in standard base64, for names that are not UTF-8.
    #[arg(long)]
    pub path_base64: Option<String>,
}

#[derive(Debug, ClapArgs)]
pub struct Budget {
    /// Stop after this many seconds; 0 means no limit.
    #[arg(long, default_value_t = 600)]
    pub max_seconds: u64,
    /// Filesystem calls per second; 0 means no limit. Each call reads the disk at most a few times, mostly not at all.
    #[arg(long, default_value_t = 1000)]
    pub max_iops: u32,
    /// Stop after this many filesystem calls.
    #[arg(long)]
    pub max_calls: Option<u64>,
}

impl From<&Budget> for Limits {
    fn from(budget: &Budget) -> Self {
        Self {
            seconds: (budget.max_seconds > 0).then_some(budget.max_seconds),
            calls: budget.max_calls,
            calls_per_second: (budget.max_iops > 0).then_some(budget.max_iops),
        }
    }
}

#[derive(Debug, ClapArgs)]
pub struct SelectionArgs {
    /// Also answer for the subdirectories, this many levels down.
    #[arg(long, default_value_t = 0)]
    pub depth: u32,
    /// Leave out subdirectories with less allocated space.
    #[arg(long, default_value_t = 0)]
    pub min_bytes: i64,
    /// Most subdirectories in one answer.
    #[arg(long, default_value_t = 1000)]
    pub limit: usize,
    /// Also list this many of the largest files (64 MiB or more).
    #[arg(long, default_value_t = 0)]
    pub large_files: usize,
}

impl From<&SelectionArgs> for Selection {
    fn from(args: &SelectionArgs) -> Self {
        Self {
            depth: args.depth,
            min_allocated: args.min_bytes,
            limit: args.limit,
            large_files: args.large_files,
        }
    }
}

#[derive(Debug, ClapArgs)]
pub struct MaxAgeArgs {
    /// Seconds since names were compared before the answer counts as stale.
    #[arg(long, default_value_t = 86_400, allow_negative_numbers = true)]
    pub max_age: i64,
    /// Seconds since the oldest file measurement before the answer counts as stale.
    #[arg(long, default_value_t = 30 * 86_400, allow_negative_numbers = true)]
    pub max_file_age: i64,
}

impl From<&MaxAgeArgs> for MaxAge {
    fn from(args: &MaxAgeArgs) -> Self {
        Self {
            structure_seconds: args.max_age,
            files_seconds: args.max_file_age,
        }
    }
}
