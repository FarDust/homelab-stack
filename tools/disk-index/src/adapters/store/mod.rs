//! The index file. It is a cache: losing it costs one full scan and nothing else.

mod claim;
mod docker;
mod inodes;
mod read;
mod write;

use std::path::{Path, PathBuf};
use std::time::Duration;

use rusqlite::config::DbConfig;
use rusqlite::{Connection, OpenFlags};

pub use claim::{Claim, ClaimRequest, ScanKind, ScanState};
pub use docker::{DockerObject, DockerSize};
pub use read::{DirectoryRow, LargeFileRow, Listed, RootRow, ScanRow};
pub use write::{Changes, Finish, Pass, PassEnd};

const SCHEMA: &str = include_str!("schema.sql");
/// "DIdx": tells an index from any other SQLite file, which is never touched.
const APPLICATION_ID: i64 = 0x4449_6478;
const SCHEMA_VERSION: i64 = 1;

#[derive(Debug, thiserror::Error)]
pub enum StoreError {
    #[error("no index at {0}; run `disk-index scan` first")]
    Missing(PathBuf),
    #[error("{0} is a SQLite file of another program; choose another --db")]
    Foreign(PathBuf),
    #[error(
        "the index has schema {found}, this program needs {SCHEMA_VERSION}; delete the index file and scan again"
    )]
    Version { found: i64 },
    #[error("the index holds an unknown value in {0}; delete the index file and scan again")]
    Corrupt(&'static str),
    #[error("index file: {0}")]
    Sqlite(#[from] rusqlite::Error),
    #[error("index directory: {0}")]
    Io(#[from] std::io::Error),
}

pub struct Store {
    connection: Connection,
}

impl Store {
    /// Opens the index for writing and creates it when it does not exist.
    pub fn open(path: &Path) -> Result<Self, StoreError> {
        if let Some(parent) = path.parent().filter(|p| !p.as_os_str().is_empty()) {
            std::fs::create_dir_all(parent)?;
        }
        let mut connection = Connection::open(path)?;
        connection.busy_timeout(Duration::from_secs(60))?;
        // Two first runs at once: the second waits here and finds the schema.
        let transaction =
            connection.transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)?;
        let tables: i64 =
            transaction.query_row("SELECT count(*) FROM sqlite_schema", [], |row| row.get(0))?;
        if tables == 0 {
            transaction.execute_batch(SCHEMA)?;
            transaction.pragma_update(None, "application_id", APPLICATION_ID)?;
            transaction.pragma_update(None, "user_version", SCHEMA_VERSION)?;
        }
        transaction.commit()?;
        check_identity(&connection, path)?;
        // Readers never wait for a scan. The log and shared-memory files stay after closing, because a reader without
        // write access to the directory cannot create them.
        connection.pragma_update_and_check(None, "journal_mode", "WAL", |_| Ok(()))?;
        connection.set_db_config(DbConfig::SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, true)?;
        connection.pragma_update(None, "synchronous", "NORMAL")?;
        connection.pragma_update(None, "journal_size_limit", 16 * 1024 * 1024)?;
        connection.pragma_update(None, "cache_size", -65_536)?;
        Ok(Self { connection })
    }

    pub fn open_read_only(path: &Path) -> Result<Self, StoreError> {
        if !path.exists() {
            return Err(StoreError::Missing(path.to_owned()));
        }
        let flags = OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX;
        let connection = Connection::open_with_flags(path, flags)?;
        connection.busy_timeout(Duration::from_secs(60))?;
        check_identity(&connection, path)?;
        Ok(Self { connection })
    }

    /// Moves the write-ahead log into the index file, so that the log does not keep its size.
    pub fn checkpoint(&self) -> Result<(), StoreError> {
        self.connection
            .query_row("PRAGMA wal_checkpoint(TRUNCATE)", [], |_| Ok(()))?;
        Ok(())
    }
}

fn check_identity(connection: &Connection, path: &Path) -> Result<(), StoreError> {
    let pragma = |name: &str| connection.pragma_query_value(None, name, |row| row.get::<_, i64>(0));
    if pragma("application_id")? != APPLICATION_ID {
        return Err(StoreError::Foreign(path.to_owned()));
    }
    match pragma("user_version")? {
        SCHEMA_VERSION => Ok(()),
        found => Err(StoreError::Version { found }),
    }
}

/// SQLite has signed integers; an inode keeps its bits.
fn signed(ino: u64) -> i64 {
    ino.cast_signed()
}

fn unsigned(ino: i64) -> u64 {
    ino.cast_unsigned()
}
