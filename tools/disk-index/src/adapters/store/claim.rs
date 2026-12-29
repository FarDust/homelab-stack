//! At most one scan per disk. A claim is a row, not a lock: whoever comes second gets the answer at once.

use rusqlite::{OptionalExtension, TransactionBehavior, params};

use super::{Store, StoreError};
use crate::application::ports::{Host, ProcessId};
use crate::domain::filesystem::Filesystem;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ScanKind {
    Scan,
    Refresh,
}

impl ScanKind {
    pub fn name(self) -> &'static str {
        match self {
            Self::Scan => "scan",
            Self::Refresh => "refresh",
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ScanState {
    Complete,
    Partial,
    Failed,
}

impl ScanState {
    pub fn name(self) -> &'static str {
        match self {
            Self::Complete => "complete",
            Self::Partial => "partial",
            Self::Failed => "failed",
        }
    }
}

pub struct ClaimRequest<'a> {
    pub kind: ScanKind,
    pub root: &'a [u8],
    pub dev: u64,
    pub filesystem: &'a Filesystem,
    /// Drops everything known about the root: the caller accepted another filesystem in its place.
    pub replace: bool,
    pub now_ns: i64,
}

#[derive(Debug)]
pub enum Claim {
    Granted {
        scan_id: i64,
        root_id: i64,
    },
    /// A living process scans a volume on the same disk.
    Busy {
        pid: i64,
        started_at_ns: i64,
    },
}

impl Store {
    pub fn claim(
        &mut self,
        host: &dyn Host,
        request: &ClaimRequest<'_>,
    ) -> Result<Claim, StoreError> {
        let me = host.this_process()?;
        let disks = host.disks(request.dev);
        let transaction = self
            .connection
            .transaction_with_behavior(TransactionBehavior::Immediate)?;
        let running: Vec<(i64, ProcessId, String, i64)> = transaction
            .prepare(
                "SELECT id, boot_id, pid, process_started, disks, started_at_ns FROM scan WHERE state = 'running'",
            )?
            .query_map([], |row| {
                let process = ProcessId {
                    boot_id: row.get(1)?,
                    pid: row.get(2)?,
                    started: row.get(3)?,
                };
                Ok((row.get(0)?, process, row.get(4)?, row.get(5)?))
            })?
            .collect::<Result<_, _>>()?;
        for (id, process, their_disks, started_at_ns) in running {
            if !host.is_running(&process) {
                // It was killed. What it stored stays, and this scan goes on from there.
                transaction.execute(
                    "UPDATE scan SET state = 'interrupted', finished_at_ns = updated_at_ns WHERE id = ?1",
                    [id],
                )?;
            } else if their_disks
                .split(' ')
                .any(|disk| disks.iter().any(|own| own == disk))
            {
                let pid = process.pid;
                transaction.commit()?;
                return Ok(Claim::Busy { pid, started_at_ns });
            }
        }
        let known: Option<i64> = transaction
            .query_row(
                "SELECT id FROM root WHERE path = ?1",
                [request.root],
                |row| row.get(0),
            )
            .optional()?;
        let root_id = match known {
            Some(id) => {
                if request.replace {
                    super::write::forget_directories(&transaction, id)?;
                }
                id
            }
            None => {
                transaction.execute(
                    "INSERT INTO root (path, dev) VALUES (?1, ?2)",
                    params![request.root, super::signed(request.dev)],
                )?;
                transaction.last_insert_rowid()
            }
        };
        // Device numbers of volumes change with a restart. The caller compared the filesystem, and inodes and change times
        // still prove what is known.
        let filesystem = request.filesystem;
        transaction.execute(
            "UPDATE root SET dev = ?2, fs_kind = ?3, fs_uuid = ?4, fs_source = ?5, fs_mount_point = ?6,
                 fs_mounted_tree = ?7, unavailable_since_ns = 0 WHERE id = ?1",
            params![
                root_id,
                super::signed(request.dev),
                filesystem.kind,
                filesystem.uuid,
                filesystem.source,
                filesystem.mount_point,
                filesystem.mounted_tree
            ],
        )?;
        transaction.execute(
            "INSERT INTO scan (root_id, kind, state, started_at_ns, updated_at_ns, boot_id, pid, process_started, disks)
             VALUES (?1, ?2, 'running', ?3, ?3, ?4, ?5, ?6, ?7)",
            params![
                root_id,
                request.kind.name(),
                request.now_ns,
                me.boot_id,
                me.pid,
                me.started,
                disks.join(" ")
            ],
        )?;
        let scan_id = transaction.last_insert_rowid();
        // Enough history to see a trend; the caller keeps the rest elsewhere.
        transaction.execute(
            "DELETE FROM scan WHERE root_id = ?1 AND id <= (
                 SELECT id FROM scan WHERE root_id = ?1 ORDER BY id DESC LIMIT 1 OFFSET 200)",
            [root_id],
        )?;
        transaction.commit()?;
        Ok(Claim::Granted { scan_id, root_id })
    }

    /// The root was not found on its filesystem. Everything known about it stays and is called stale from now on.
    pub fn mark_unavailable(&self, root_id: i64, now_ns: i64) -> Result<(), StoreError> {
        self.connection.execute(
            "UPDATE root SET unavailable_since_ns = ?2 WHERE id = ?1 AND unavailable_since_ns = 0",
            params![root_id, now_ns],
        )?;
        Ok(())
    }

    /// Ends a claim that produced no sums.
    pub fn fail(&self, scan_id: i64, now_ns: i64) -> Result<(), StoreError> {
        self.connection.execute(
            "UPDATE scan SET state = ?2, finished_at_ns = ?3 WHERE id = ?1",
            params![scan_id, ScanState::Failed.name(), now_ns],
        )?;
        Ok(())
    }
}
