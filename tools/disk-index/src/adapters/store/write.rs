//! What a scan stores: small batches while it reads, the sums in one transaction at the end.

use std::collections::{HashMap, HashSet};

use rusqlite::{Connection, TransactionBehavior, params};

use super::claim::ScanState;
use super::{Store, StoreError, signed};
use crate::domain::facts::{FileRows, HardLink};
use crate::domain::forest::{Forest, Index, Node};
use crate::domain::protection::Hint;
use crate::domain::rollup::Rollup;

/// Directories whose rows differ from the stored ones.
#[derive(Debug, Default)]
pub struct Changes {
    pub touched: Vec<Index>,
    pub rows: Vec<(Index, FileRows)>,
}

impl Changes {
    pub fn is_empty(&self) -> bool {
        self.touched.is_empty() && self.rows.is_empty()
    }
}

/// Where the structure pass of a root stands.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Pass {
    pub started_at_ns: i64,
    pub cursor: u64,
}

/// The end of a scan.
pub struct Finish<'a> {
    pub scan_id: i64,
    pub root_id: i64,
    pub state: ScanState,
    pub now_ns: i64,
    pub report: &'a str,
    /// Set by a scan, not by a refresh: the pass that goes on next time, or the start of the one that ended.
    pub pass: Option<PassEnd>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum PassEnd {
    Open(Pass),
    Done { started_at_ns: i64 },
}

const INSERT: &str =
    "INSERT INTO directory (root_id, parent_id, name, ino, mtime_ns, ctime_ns, uid, state,
    measured_at_ns, own_allocated, own_apparent, own_files, own_newest_mtime, own_newest_atime,
    own_newest_atime_outside_git, own_owner, own_mount_points, own_sockets, own_unreadable, deferred)
    VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12, ?13, ?14, ?15, ?16, ?17, ?18, ?19, ?20)";
/// Takes the row id where INSERT takes the parent, so that both statements share their parameters.
const UPDATE: &str = "UPDATE directory SET name = ?3, ino = ?4, mtime_ns = ?5, ctime_ns = ?6, uid = ?7, state = ?8,
    measured_at_ns = ?9, own_allocated = ?10, own_apparent = ?11, own_files = ?12, own_newest_mtime = ?13,
    own_newest_atime = ?14, own_newest_atime_outside_git = ?15, own_owner = ?16, own_mount_points = ?17,
    own_sockets = ?18, own_unreadable = ?19, deferred = ?20 WHERE id = ?2 AND root_id = ?1";

fn store_node(
    connection: &Connection,
    sql: &str,
    root_id: i64,
    second: Option<i64>,
    node: &Node,
) -> rusqlite::Result<usize> {
    let own = &node.own;
    connection.prepare_cached(sql)?.execute(params![
        root_id,
        second,
        &*node.name,
        signed(node.ino),
        node.mtime_ns,
        node.ctime_ns,
        node.uid,
        node.state as i64,
        node.measured_at_ns,
        own.allocated,
        own.apparent,
        own.files,
        own.newest_mtime,
        own.newest_atime,
        own.newest_atime_outside_git,
        own.owner.code(),
        own.mount_points,
        own.sockets,
        own.unreadable,
        node.deferred
    ])
}

fn store_file_rows(connection: &Connection, id: i64, rows: &FileRows) -> rusqlite::Result<()> {
    delete_file_rows(connection, id)?;
    for link in &rows.links {
        connection
            .prepare_cached(
                "INSERT INTO hard_link (directory_id, ino, links_here, nlink, allocated, size)
                 VALUES (?1, ?2, ?3, ?4, ?5, ?6)",
            )?
            .execute(params![
                id,
                signed(link.ino),
                link.links_here,
                link.nlink,
                link.allocated,
                link.size
            ])?;
    }
    if !rows.single.is_empty() {
        connection
            .prepare_cached("INSERT INTO single_link (directory_id, inodes) VALUES (?1, ?2)")?
            .execute(params![id, super::inodes::encode(&rows.single)])?;
    }
    for (hint, name) in &rows.hints {
        connection
            .prepare_cached(
                "INSERT INTO protected_name (directory_id, hint, name) VALUES (?1, ?2, ?3)",
            )?
            .execute(params![id, *hint as i64, name])?;
    }
    for file in &rows.large {
        let stat = &file.stat;
        connection
            .prepare_cached(
                "INSERT INTO large_file (directory_id, name, ino, nlink, uid, allocated, size, mtime, atime)
                 VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9)",
            )?
            .execute(params![
                id,
                file.name,
                signed(stat.ino),
                signed(stat.nlink),
                stat.uid,
                stat.allocated,
                stat.size,
                stat.mtime_ns.div_euclid(1_000_000_000),
                stat.atime_ns.div_euclid(1_000_000_000)
            ])?;
    }
    Ok(())
}

fn delete_file_rows(connection: &Connection, id: i64) -> rusqlite::Result<()> {
    for sql in [
        "DELETE FROM hard_link WHERE directory_id = ?1",
        "DELETE FROM single_link WHERE directory_id = ?1",
        "DELETE FROM large_file WHERE directory_id = ?1",
        "DELETE FROM protected_name WHERE directory_id = ?1",
    ] {
        connection.prepare_cached(sql)?.execute([id])?;
    }
    Ok(())
}

/// Leaves a root as if it had never been scanned.
pub(super) fn forget_directories(connection: &Connection, root_id: i64) -> rusqlite::Result<()> {
    for table in ["hard_link", "single_link", "large_file", "protected_name"] {
        connection.execute(
            &format!(
                "DELETE FROM {table} WHERE directory_id IN (SELECT id FROM directory WHERE root_id = ?1)"
            ),
            [root_id],
        )?;
    }
    connection.execute("DELETE FROM directory WHERE root_id = ?1", [root_id])?;
    connection.execute(
        "UPDATE root SET structure_as_of_ns = 0, pass_started_at_ns = 0, pass_cursor = '0' WHERE id = ?1",
        [root_id],
    )?;
    Ok(())
}

impl Store {
    /// Stores what was read since the last call. After a crash the index holds every batch that ended.
    pub fn flush(
        &mut self,
        scan_id: i64,
        root_id: i64,
        forest: &mut Forest,
        changes: &mut Changes,
        pass: Option<Pass>,
        now_ns: i64,
    ) -> Result<(), StoreError> {
        let transaction = self
            .connection
            .transaction_with_behavior(TransactionBehavior::Immediate)?;
        for id in forest.take_removed_ids() {
            transaction
                .prepare_cached("DELETE FROM directory WHERE id = ?1")?
                .execute([id])?;
            delete_file_rows(&transaction, id)?;
        }
        // A parent has a lower position than its children, so it has an id before they need it.
        changes.touched.sort_unstable();
        changes.touched.dedup();
        for index in changes.touched.drain(..) {
            let node = forest.node(index);
            if node.removed {
                continue;
            }
            if node.id == 0 {
                let parent = node.parent.map(|parent| forest.node(parent).id);
                store_node(&transaction, INSERT, root_id, parent, node)?;
                forest.node_mut(index).id = transaction.last_insert_rowid();
            } else {
                store_node(&transaction, UPDATE, root_id, Some(node.id), node)?;
            }
        }
        for (index, rows) in changes.rows.drain(..) {
            let node = forest.node(index);
            if !node.removed {
                store_file_rows(&transaction, node.id, &rows)?;
            }
        }
        transaction.execute(
            "UPDATE scan SET updated_at_ns = ?2 WHERE id = ?1",
            params![scan_id, now_ns],
        )?;
        if let Some(pass) = pass {
            store_pass(&transaction, root_id, pass)?;
        }
        transaction.commit()?;
        Ok(())
    }

    /// Publishes the sums, the state of the pass and the end of the scan at once.
    pub fn finish(
        &mut self,
        forest: &Forest,
        sums: &[Rollup],
        end: &Finish<'_>,
    ) -> Result<(), StoreError> {
        let transaction = self
            .connection
            .transaction_with_behavior(TransactionBehavior::Immediate)?;
        {
            let mut update = transaction.prepare(
                "UPDATE directory SET allocated = ?2, apparent = ?3, reclaimable = ?4, files = ?5, directories = ?6,
                     newest_mtime = ?7, newest_atime = ?8, newest_atime_outside_git = ?9, owner = ?10,
                     mount_points = ?11, sockets = ?12, unreadable = ?13, missing = ?14, oldest_measured_at_ns = ?15,
                     protection = ?16, protected_by = ?17
                 WHERE id = ?1",
            )?;
            for (index, node) in forest.alive() {
                let sum = &sums[index as usize];
                if node.stored_sums == Some(sum.fingerprint()) {
                    continue;
                }
                update.execute(params![
                    node.id,
                    sum.allocated,
                    sum.apparent,
                    sum.reclaimable,
                    sum.files,
                    sum.directories,
                    sum.newest_mtime,
                    sum.newest_atime,
                    sum.newest_atime_outside_git,
                    sum.owner.code(),
                    sum.mount_points,
                    sum.sockets,
                    sum.unreadable,
                    sum.missing,
                    sum.oldest_measured_at_ns,
                    sum.protection.as_ref().map_or(0, |found| found.rule as i64),
                    sum.protection.as_ref().map(|found| &*found.path)
                ])?;
            }
        }
        match end.pass {
            Some(PassEnd::Open(pass)) => store_pass(&transaction, end.root_id, pass)?,
            Some(PassEnd::Done { started_at_ns }) => {
                transaction.execute(
                    "UPDATE root SET structure_as_of_ns = ?2, pass_started_at_ns = 0, pass_cursor = '0' WHERE id = ?1",
                    params![end.root_id, started_at_ns],
                )?;
            }
            // After a refresh the sums above wait for the next scan. A protected file found in it does not wait.
            None => {
                if let Some(found) = &sums[0].protection {
                    transaction.execute(
                        "WITH RECURSIVE above (id) AS (
                             SELECT parent_id FROM directory WHERE id = ?1
                             UNION ALL SELECT d.parent_id FROM above a JOIN directory d ON d.id = a.id)
                         UPDATE directory SET protection = ?2, protected_by = ?3, reclaimable = 0
                         WHERE protection = 0 AND id IN (SELECT id FROM above WHERE id IS NOT NULL)",
                        params![forest.node(0).id, found.rule as i64, &*found.path],
                    )?;
                }
            }
        }
        transaction.execute(
            "UPDATE scan SET state = ?2, updated_at_ns = ?3, finished_at_ns = ?3, report = ?4 WHERE id = ?1",
            params![end.scan_id, end.state.name(), end.now_ns, end.report],
        )?;
        transaction.commit()?;
        Ok(())
    }

    /// Makes sure that the directories from the root down to `names` have rows, and returns the id of the last one.
    ///
    /// `names` holds each name with its inode. A row whose inode differs belongs to a deleted directory; it is reset, and
    /// its sums go at once, because the run can end before it has new ones.
    pub fn ensure_path(
        &mut self,
        root_id: i64,
        root_ino: u64,
        names: &[(&[u8], u64)],
    ) -> Result<i64, StoreError> {
        let transaction = self
            .connection
            .transaction_with_behavior(TransactionBehavior::Immediate)?;
        let mut parent: Option<i64> = None;
        let steps = std::iter::once((&b""[..], root_ino)).chain(names.iter().copied());
        for (name, ino) in steps {
            let known = super::read::child(&transaction, root_id, parent, name)?;
            parent = Some(match known {
                Some((id, known_ino)) if known_ino == ino => id,
                Some((id, _)) => {
                    transaction.execute(
                        "UPDATE directory SET ino = ?2, ctime_ns = 0, state = 0, allocated = NULL, missing = NULL
                         WHERE id = ?1",
                        params![id, signed(ino)],
                    )?;
                    id
                }
                None => {
                    let node = Node::pending(None, name.to_vec(), ino);
                    store_node(&transaction, INSERT, root_id, parent, &node)?;
                    transaction.last_insert_rowid()
                }
            });
        }
        transaction.commit()?;
        parent.ok_or(StoreError::Corrupt("directory.parent_id"))
    }

    /// Directories of a loaded tree that hold one of these inodes under its only known name.
    pub fn holders(
        &self,
        forest: &Forest,
        inodes: &HashSet<u64>,
    ) -> Result<Vec<Index>, StoreError> {
        let by_id: HashMap<i64, Index> = forest.alive().map(|(i, node)| (node.id, i)).collect();
        let mut statement = self
            .connection
            .prepare("SELECT directory_id, inodes FROM single_link")?;
        let mut rows = statement.query([])?;
        let mut holders = Vec::new();
        while let Some(row) = rows.next()? {
            let Some(index) = by_id.get(&row.get(0)?) else {
                continue;
            };
            let stored: Vec<u8> = row.get(1)?;
            let held =
                super::inodes::decode(&stored).ok_or(StoreError::Corrupt("single_link.inodes"))?;
            if held.iter().any(|ino| inodes.contains(ino)) {
                holders.push(*index);
            }
        }
        Ok(holders)
    }

    /// The hints about protected files of a loaded tree, by position.
    pub fn hints(&self, forest: &Forest) -> Result<Vec<(Index, Hint, Vec<u8>)>, StoreError> {
        let by_id: HashMap<i64, Index> = forest.alive().map(|(i, node)| (node.id, i)).collect();
        let mut statement = self
            .connection
            .prepare("SELECT directory_id, hint, name FROM protected_name")?;
        let mut rows = statement.query([])?;
        let mut hints = Vec::new();
        while let Some(row) = rows.next()? {
            if let Some(index) = by_id.get(&row.get(0)?) {
                let hint = Hint::from_code(row.get(1)?)
                    .ok_or(StoreError::Corrupt("protected_name.hint"))?;
                hints.push((*index, hint, row.get(2)?));
            }
        }
        Ok(hints)
    }

    /// The hard links of a loaded tree, by position.
    pub fn hard_links(&self, forest: &Forest) -> Result<Vec<(Index, HardLink)>, StoreError> {
        let mut by_id: Vec<(i64, Index)> = forest.alive().map(|(i, node)| (node.id, i)).collect();
        by_id.sort_unstable();
        let mut links = Vec::new();
        let mut statement = self.connection.prepare(
            "SELECT directory_id, ino, links_here, nlink, allocated, size FROM hard_link
             WHERE directory_id BETWEEN ?1 AND ?2",
        )?;
        let (first, last) = match (by_id.first(), by_id.last()) {
            (Some(first), Some(last)) => (first.0, last.0),
            _ => return Ok(links),
        };
        let mut rows = statement.query([first, last])?;
        while let Some(row) = rows.next()? {
            let id: i64 = row.get(0)?;
            // Rows of another tree lie between the ids of this one.
            let Ok(place) = by_id.binary_search_by_key(&id, |(id, _)| *id) else {
                continue;
            };
            let link = HardLink {
                ino: super::unsigned(row.get(1)?),
                links_here: row.get(2)?,
                nlink: row.get(3)?,
                allocated: row.get(4)?,
                size: row.get(5)?,
            };
            links.push((by_id[place].1, link));
        }
        Ok(links)
    }
}

fn store_pass(connection: &Connection, root_id: i64, pass: Pass) -> rusqlite::Result<()> {
    connection
        .prepare_cached("UPDATE root SET pass_started_at_ns = ?2, pass_cursor = ?3 WHERE id = ?1")?
        .execute(params![
            root_id,
            pass.started_at_ns,
            pass.cursor.to_string()
        ])?;
    Ok(())
}
