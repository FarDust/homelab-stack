//! The JSON answers and the exit codes. `schema/disk-index.v1.schema.json` is generated from these types.
//!
//! Within schema version 1 a field may be added; none is removed, renamed or given another meaning.

use base64ct::{Base64, Encoding};
use schemars::JsonSchema;
use serde::{Deserialize, Serialize};

use crate::adapters::store::DockerSize;
use crate::application::scan::Counters;
use crate::domain::protection::ProtectionRule;

pub const SCHEMA_VERSION: &str = "1.0";

/// How much an answer can be trusted. Each status has its own exit code.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize, JsonSchema)]
#[serde(rename_all = "snake_case")]
pub enum Status {
    /// Exit 0. Nothing is missing and nothing is older than the caller accepts.
    Complete,
    /// Exit 10. Part of the tree was not read; the answer says how much.
    Partial,
    /// Exit 11. Nothing is missing, but the figures are older than the caller accepts.
    Stale,
    /// Exit 12. Another process scans a volume on the same disk; nothing was read, the index is as it was.
    AlreadyRunning,
    /// Exit 1. No answer. (Exit 2 is a wrong command line, without JSON.)
    Error,
}

impl Status {
    pub fn exit_code(self) -> u8 {
        match self {
            Self::Complete => 0,
            Self::Error => 1,
            Self::Partial => 10,
            Self::Stale => 11,
            Self::AlreadyRunning => 12,
        }
    }
}

#[derive(Clone, Debug, Serialize, Deserialize, JsonSchema)]
pub struct Document {
    pub schema_version: String,
    pub tool_version: String,
    /// Unix time in seconds.
    pub generated_at: i64,
    pub status: Status,
    pub exit_code: u8,
    #[serde(flatten)]
    pub answer: Answer,
}

#[derive(Clone, Debug, Serialize, Deserialize, JsonSchema)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub enum Answer {
    Query(QueryAnswer),
    Scan(ScanAnswer),
    Refresh(ScanAnswer),
    Export(ExportAnswer),
    DockerSizes(DockerSizesAnswer),
    Error(ErrorAnswer),
}

/// A path is bytes. `text` is absent when they are not UTF-8; `base64` is always there.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize, JsonSchema)]
pub struct PathName {
    pub text: Option<String>,
    pub base64: String,
}

impl PathName {
    pub fn new(path: &[u8]) -> Self {
        Self {
            text: std::str::from_utf8(path).ok().map(str::to_owned),
            base64: Base64::encode_string(path),
        }
    }

    pub fn decode(base64: &str) -> Option<Vec<u8>> {
        Base64::decode_vec(base64).ok()
    }
}

/// Which figures may differ from the disk now.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize, JsonSchema)]
#[serde(rename_all = "snake_case")]
pub enum StalenessKind {
    /// Every file was measured when the names were last compared.
    SinceLastScan,
    /// Names are as of `structure_as_of`; a file that was written or read in place since `files_measured_since` can
    /// have another size or time. This is what an unchanged directory cannot show.
    FileFactsOlderThanStructure,
    /// Some directory was never listed.
    Unknown,
    /// The last attempt did not find the root on its filesystem, as with a disk that is not mounted. The figures are from
    /// before, and the answer is never `complete`.
    RootUnavailable,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize, JsonSchema)]
pub struct Staleness {
    pub kind: StalenessKind,
    /// Unix seconds. Every entry added, removed or renamed before this time is reflected.
    pub structure_as_of: Option<i64>,
    pub structure_age_seconds: Option<i64>,
    /// Unix seconds. No file in the tree was measured before this time.
    pub files_measured_since: Option<i64>,
    pub files_age_seconds: Option<i64>,
    /// Unix seconds, with `root_unavailable` only.
    pub unavailable_since: Option<i64>,
}

/// Whether a tree or a file must stay, by the rules that no cleaner can switch off.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize, JsonSchema)]
#[serde(rename_all = "snake_case")]
pub enum ProtectionState {
    /// It is, holds or belongs to protected data; `rule` and `path` say which.
    Protected,
    /// Everything was read and no rule applies. This does not say that it can go.
    NoneFound,
    /// Part of it was not read, so it can hold protected data. Never a candidate.
    Unknown,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize, JsonSchema)]
pub struct Protection {
    pub state: ProtectionState,
    pub rule: Option<ProtectionRule>,
    /// The protected root, model folder or file that decides it.
    pub path: Option<PathName>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize, JsonSchema)]
#[serde(rename_all = "snake_case")]
pub enum ListingState {
    Listed,
    Pending,
    Denied,
    Failed,
    /// Another filesystem starts here, such as a btrfs subvolume. It was not entered.
    OtherFilesystem,
}

/// Sums over a directory and everything below it on the same filesystem. Times are Unix seconds.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize, JsonSchema)]
pub struct TreeSums {
    /// Allocated blocks, every inode once.
    pub allocated_bytes: i64,
    /// Sizes of regular files, every inode once. Larger than `allocated_bytes` for sparse files.
    pub apparent_bytes: i64,
    /// Allocated blocks without inodes that also have a name outside this tree: what removing it can free. Absent unless
    /// `protection.state` is `none_found`.
    pub reclaimable_bytes: Option<i64>,
    /// Entries below the directory: `files` + `directories`.
    pub entries: i64,
    /// Entries that are not directories; each hard link is one.
    pub files: i64,
    pub directories: i64,
    /// Newest modification of any entry, the directories included.
    pub newest_mtime: Option<i64>,
    /// Newest read of a regular file, as precise as the mount option (`relatime`, `noatime`) allows.
    pub newest_atime: Option<i64>,
    /// The same without `.git` directories and git's own files, which every git command reads.
    pub newest_atime_outside_git: Option<i64>,
    /// `true` when every entry belongs to `owner_uid`; absent when unread entries leave it open.
    pub single_owner: Option<bool>,
    /// Places in the tree where another filesystem is mounted; nothing below them is counted.
    pub mount_points: i64,
    pub sockets: i64,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize, JsonSchema)]
pub struct Tree {
    pub path: PathName,
    /// Levels below the queried path.
    pub depth: u32,
    /// `st_dev` at the last scan. It can change with a restart.
    pub device: u64,
    pub inode: u64,
    pub mtime_ns: Option<i64>,
    /// Absent when the directory changed within two seconds of its listing, so that its times prove nothing.
    pub ctime_ns: Option<i64>,
    pub owner_uid: Option<u32>,
    pub listing: ListingState,
    /// Blocks of the directory and of its own files with one link, without subdirectories.
    pub own_allocated_bytes: i64,
    /// `true` when every directory was listed and every entry measured.
    pub complete: bool,
    /// Directories that were never listed or could not be read the last time.
    pub missing_directories: i64,
    /// Entries whose size could not be read.
    pub unreadable_entries: i64,
    /// Absent until the scan that found the directory ends.
    pub sums: Option<TreeSums>,
    pub protection: Protection,
    pub staleness: Staleness,
}

/// A file with at least 64 MiB allocated. Smaller files are only part of the sums.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize, JsonSchema)]
pub struct LargeFile {
    pub path: PathName,
    pub inode: u64,
    pub links: i64,
    pub owner_uid: u32,
    pub allocated_bytes: i64,
    pub size_bytes: i64,
    pub mtime: i64,
    pub atime: i64,
    pub protection: Protection,
}

#[derive(Clone, Debug, Serialize, Deserialize, JsonSchema)]
pub struct QueryAnswer {
    /// The queried directory first, then what `--depth` asked for. Without a path: the indexed roots.
    pub trees: Vec<Tree>,
    /// `true` when `--limit` cut `trees` short.
    pub truncated: bool,
    pub large_files: Vec<LargeFile>,
    /// Every directory below the queried path where another filesystem starts without a mount, such as a btrfs subvolume.
    /// None was entered, so the answer is partial. Each can be scanned as a root of its own.
    pub skipped_filesystems: Vec<PathName>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize, JsonSchema)]
#[serde(rename_all = "snake_case")]
pub enum StoppedBy {
    TimeBudget,
    CallBudget,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize, JsonSchema)]
pub struct RunningScan {
    pub pid: i64,
    pub started_at: i64,
}

#[derive(Clone, Debug, Serialize, Deserialize, JsonSchema)]
pub struct ScanAnswer {
    /// The scanned root or the refreshed tree; absent when another scan was running.
    pub tree: Option<Tree>,
    /// Set when the budget ended the run early. The next run goes on from there.
    pub stopped_by: Option<StoppedBy>,
    /// Known directories that this run did not reach.
    pub unvisited_directories: u64,
    /// As in a query.
    pub skipped_filesystems: Vec<PathName>,
    pub counters: Option<Counters>,
    pub running: Option<RunningScan>,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize, JsonSchema)]
pub struct LastScan {
    /// `running`, `complete`, `partial`, `failed` or `interrupted`.
    pub state: String,
    pub started_at: i64,
    pub finished_at: Option<i64>,
    pub counters: Option<Counters>,
}

/// One row for a table of roots over time.
#[derive(Clone, Debug, Serialize, Deserialize, JsonSchema)]
pub struct RootSummary {
    pub host: String,
    pub root: Tree,
    /// A structure pass has begun and not ended.
    pub pass_open: bool,
    /// As in a query.
    pub skipped_filesystems: Vec<PathName>,
    pub last_scan: Option<LastScan>,
}

#[derive(Clone, Debug, Serialize, Deserialize, JsonSchema)]
pub struct ExportAnswer {
    pub roots: Vec<RootSummary>,
}

#[derive(Clone, Debug, Serialize, Deserialize, JsonSchema)]
pub struct DockerSizesAnswer {
    /// Unix seconds when the caller asked Docker; absent when nothing was stored.
    pub observed_at: Option<i64>,
    pub age_seconds: Option<i64>,
    pub sizes: Vec<DockerSize>,
}

/// Input of `docker-sizes put`: one complete answer of the Docker API, reduced to these fields.
#[derive(Clone, Debug, Serialize, Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct DockerSizesInput {
    pub observed_at: i64,
    pub sizes: Vec<DockerSize>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize, JsonSchema)]
#[serde(rename_all = "snake_case")]
pub enum ErrorCode {
    /// No index file yet.
    NoIndex,
    /// No indexed root holds the path, or the last scan did not see it.
    NotIndexed,
    NotADirectory,
    PermissionDenied,
    OtherFilesystem,
    /// The root is not on the filesystem it was indexed on: the disk is not mounted, or it is another one. The index
    /// keeps what it knows and calls it stale.
    FilesystemChanged,
    InvalidInput,
    /// The index file is damaged, of another version or of another program.
    IndexUnusable,
    Filesystem,
}

#[derive(Clone, Debug, Serialize, Deserialize, JsonSchema)]
pub struct ErrorAnswer {
    pub code: ErrorCode,
    pub message: String,
}

/// The JSON Schema of `Document`, with the `docker-sizes put` input among its definitions.
pub fn schema() -> serde_json::Value {
    let mut generator = schemars::SchemaGenerator::default();
    generator.subschema_for::<DockerSizesInput>();
    let mut schema = generator.into_root_schema_for::<Document>();
    schema.insert("title".into(), "disk-index answers, version 1".into());
    schema.to_value()
}
