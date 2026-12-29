//! Loading a tree for a scan, and rows for an answer.

use std::collections::VecDeque;

use rusqlite::{Connection, OptionalExtension, Row, params};

use super::write::Pass;
use super::{Store, StoreError, unsigned};
use crate::domain::facts::{DirState, OwnFacts, Owner};
use crate::domain::filesystem::Filesystem;
use crate::domain::forest::{Forest, Index, Node};
use crate::domain::paths::{join, relative};
use crate::domain::protection::{Protected, ProtectionRule};
use crate::domain::rollup::Rollup;

const COLUMNS: &str = "d.id, d.parent_id, d.name, d.ino, d.mtime_ns, d.ctime_ns, d.uid, d.state, d.measured_at_ns,
    d.own_allocated, d.own_apparent, d.own_files, d.own_newest_mtime, d.own_newest_atime,
    d.own_newest_atime_outside_git, d.own_owner, d.own_mount_points, d.own_sockets, d.own_unreadable,
    d.allocated, d.apparent, d.reclaimable, d.files, d.directories, d.newest_mtime, d.newest_atime,
    d.newest_atime_outside_git, d.owner, d.mount_points, d.sockets, d.unreadable, d.missing, d.oldest_measured_at_ns,
    d.protection, d.protected_by, d.deferred";

const BELOW: &str = "WITH RECURSIVE below (id) AS (
    SELECT ?1 UNION ALL SELECT c.id FROM below b JOIN directory c ON c.parent_id = b.id)";

#[derive(Clone, Debug)]
pub struct RootRow {
    pub id: i64,
    pub path: Vec<u8>,
    pub dev: u64,
    pub pass: Option<Pass>,
    pub structure_as_of_ns: i64,
    /// Where the root was at the last scan, absent before the first one.
    pub filesystem: Option<Filesystem>,
    /// Since when it could not be found there, 0 when the last attempt found it.
    pub unavailable_since_ns: i64,
}

/// One stored directory with its sums, which are absent until the scan that found it ends.
#[derive(Clone, Debug)]
pub struct DirectoryRow {
    pub id: i64,
    pub node: Node,
    pub sums: Option<Rollup>,
}

#[derive(Clone, Debug)]
pub struct Listed {
    pub path: Vec<u8>,
    pub depth: u32,
    pub row: DirectoryRow,
}

#[derive(Clone, Debug)]
pub struct ScanRow {
    pub kind: String,
    pub state: String,
    pub started_at_ns: i64,
    pub finished_at_ns: Option<i64>,
    pub report: Option<String>,
}

#[derive(Clone, Debug)]
pub struct LargeFileRow {
    pub directory_id: i64,
    pub name: Vec<u8>,
    pub ino: u64,
    pub nlink: i64,
    pub uid: u32,
    pub allocated: i64,
    pub size: i64,
    pub mtime: i64,
    pub atime: i64,
}

fn directory_row(row: &Row<'_>) -> Result<(Option<i64>, DirectoryRow), StoreError> {
    let state = DirState::from_code(row.get(7)?).ok_or(StoreError::Corrupt("directory.state"))?;
    let protection = match row.get(33)? {
        0 => None,
        code => Some(Protected {
            rule: ProtectionRule::from_code(code)
                .ok_or(StoreError::Corrupt("directory.protection"))?,
            path: row.get::<_, Vec<u8>>(34)?.into_boxed_slice(),
        }),
    };
    let sums = match row.get::<_, Option<i64>>(19)? {
        None => None,
        Some(allocated) => Some(Rollup {
            allocated,
            apparent: row.get(20)?,
            reclaimable: row.get(21)?,
            files: row.get(22)?,
            directories: row.get(23)?,
            newest_mtime: row.get(24)?,
            newest_atime: row.get(25)?,
            newest_atime_outside_git: row.get(26)?,
            owner: Owner::from_code(row.get(27)?),
            mount_points: row.get(28)?,
            sockets: row.get(29)?,
            unreadable: row.get(30)?,
            missing: row.get(31)?,
            oldest_measured_at_ns: row.get(32)?,
            protection,
        }),
    };
    let node = Node {
        id: row.get(0)?,
        parent: None,
        name: row.get::<_, Vec<u8>>(2)?.into_boxed_slice(),
        ino: unsigned(row.get(3)?),
        mtime_ns: row.get(4)?,
        ctime_ns: row.get(5)?,
        uid: row.get(6)?,
        state,
        measured_at_ns: row.get(8)?,
        own: OwnFacts {
            allocated: row.get(9)?,
            apparent: row.get(10)?,
            files: row.get(11)?,
            newest_mtime: row.get(12)?,
            newest_atime: row.get(13)?,
            newest_atime_outside_git: row.get(14)?,
            owner: Owner::from_code(row.get(15)?),
            mount_points: row.get(16)?,
            sockets: row.get(17)?,
            unreadable: row.get(18)?,
        },
        deferred: row.get(35)?,
        children: Vec::new(),
        removed: false,
        stored_sums: sums.as_ref().map(Rollup::fingerprint),
    };
    let parent = row.get(1)?;
    let stored = DirectoryRow {
        id: node.id,
        node,
        sums,
    };
    Ok((parent, stored))
}

/// Id and inode of a child by name; the root is the child of nothing.
pub(super) fn child(
    connection: &Connection,
    root_id: i64,
    parent: Option<i64>,
    name: &[u8],
) -> rusqlite::Result<Option<(i64, u64)>> {
    connection
        .prepare_cached(
            "SELECT id, ino FROM directory WHERE parent_id IS ?1 AND name = ?2 AND root_id = ?3",
        )?
        .query_row(params![parent, name, root_id], |row| {
            Ok((row.get(0)?, unsigned(row.get(1)?)))
        })
        .optional()
}

impl Store {
    pub fn roots(&self) -> Result<Vec<RootRow>, StoreError> {
        let mut statement = self.connection.prepare(
            "SELECT id, path, dev, pass_started_at_ns, pass_cursor, structure_as_of_ns, unavailable_since_ns,
                 fs_kind, fs_uuid, fs_source, fs_mount_point, fs_mounted_tree FROM root ORDER BY path",
        )?;
        let mut rows = statement.query([])?;
        let mut roots = Vec::new();
        while let Some(row) = rows.next()? {
            let started_at_ns: i64 = row.get(3)?;
            let cursor: String = row.get(4)?;
            let cursor = cursor
                .parse()
                .map_err(|_| StoreError::Corrupt("root.pass_cursor"))?;
            roots.push(RootRow {
                id: row.get(0)?,
                path: row.get(1)?,
                dev: unsigned(row.get(2)?),
                pass: (started_at_ns != 0).then_some(Pass {
                    started_at_ns,
                    cursor,
                }),
                structure_as_of_ns: row.get(5)?,
                unavailable_since_ns: row.get(6)?,
                filesystem: match row.get(7)? {
                    None => None,
                    Some(kind) => Some(Filesystem {
                        kind,
                        uuid: row.get(8)?,
                        source: row.get(9)?,
                        mount_point: row.get(10)?,
                        mounted_tree: row.get(11)?,
                    }),
                },
            });
        }
        Ok(roots)
    }

    /// The innermost root that holds `path`.
    pub fn root_of(&self, path: &[u8]) -> Result<Option<RootRow>, StoreError> {
        Ok(self
            .roots()?
            .into_iter()
            .filter(|root| relative(&root.path, path).is_some())
            .max_by_key(|root| root.path.len()))
    }

    /// Every known directory of a root, or only the root itself, unlisted, before its first scan.
    pub fn load_root(&self, root: &RootRow, ino: u64) -> Result<Forest, StoreError> {
        let sql = format!("SELECT {COLUMNS} FROM directory d WHERE d.root_id = ?1 ORDER BY d.id");
        let mut nodes = self.load(&sql, root.id)?;
        if nodes.is_empty() {
            nodes.push(Node::pending(None, Vec::new(), ino));
        }
        Ok(Forest::new(root.path.clone(), nodes))
    }

    /// One directory and everything known below it.
    pub fn load_tree(&self, path: Vec<u8>, id: i64) -> Result<Forest, StoreError> {
        let sql = format!(
            "{BELOW} SELECT {COLUMNS} FROM directory d WHERE d.id IN (SELECT id FROM below) ORDER BY d.id"
        );
        Ok(Forest::new(path, self.load(&sql, id)?))
    }

    /// Ordered by id, so a parent, which was stored first, comes before its children.
    fn load(&self, sql: &str, key: i64) -> Result<Vec<Node>, StoreError> {
        let mut statement = self.connection.prepare(sql)?;
        let mut rows = statement.query([key])?;
        let mut nodes: Vec<Node> = Vec::new();
        let mut ids: Vec<i64> = Vec::new();
        while let Some(row) = rows.next()? {
            let (parent, stored) = directory_row(row)?;
            let mut node = stored.node;
            if !nodes.is_empty() {
                let place = parent
                    .and_then(|parent| ids.binary_search(&parent).ok())
                    .ok_or(StoreError::Corrupt("directory.parent_id"))?;
                node.parent = Some(
                    Index::try_from(place)
                        .map_err(|_| StoreError::Corrupt("directory.parent_id"))?,
                );
            }
            ids.push(stored.id);
            nodes.push(node);
        }
        Ok(nodes)
    }

    /// The row of one directory by the names below its root.
    pub fn directory(
        &self,
        root_id: i64,
        names: &[&[u8]],
    ) -> Result<Option<DirectoryRow>, StoreError> {
        let mut current = child(&self.connection, root_id, None, b"")?;
        for name in names {
            let Some((id, _)) = current else { break };
            current = child(&self.connection, root_id, Some(id), name)?;
        }
        let Some((id, _)) = current else {
            return Ok(None);
        };
        let sql = format!("SELECT {COLUMNS} FROM directory d WHERE d.id = ?1");
        let mut statement = self.connection.prepare_cached(&sql)?;
        let mut rows = statement.query([id])?;
        match rows.next()? {
            Some(row) => Ok(Some(directory_row(row)?.1)),
            None => Ok(None),
        }
    }

    /// Subdirectories down to `depth`, level by level and the largest first in every directory. Directories whose sums are not known yet
    /// come first: they are never left out by a size filter.
    pub fn below(
        &self,
        top: &Listed,
        depth: u32,
        min_allocated: i64,
        limit: usize,
    ) -> Result<(Vec<Listed>, bool), StoreError> {
        let sql = format!(
            "SELECT {COLUMNS} FROM directory d
             WHERE d.parent_id = ?1 AND (d.allocated IS NULL OR d.allocated >= ?2)
             ORDER BY d.allocated IS NOT NULL, d.allocated DESC, d.name"
        );
        let mut statement = self.connection.prepare(&sql)?;
        let mut found = Vec::new();
        let mut todo = VecDeque::from([(top.path.clone(), top.row.id, 1)]);
        while let Some((path, id, level)) = todo.pop_front() {
            if level > depth {
                continue;
            }
            let mut rows = statement.query(params![id, min_allocated])?;
            while let Some(row) = rows.next()? {
                if found.len() == limit {
                    return Ok((found, true));
                }
                let row = directory_row(row)?.1;
                let path = join(&path, &row.node.name);
                todo.push_back((path.clone(), row.id, level + 1));
                found.push(Listed {
                    path,
                    depth: level,
                    row,
                });
            }
        }
        Ok((found, false))
    }

    /// The largest stored files below a directory, with their full paths.
    pub fn large_files(
        &self,
        top: &Listed,
        limit: usize,
    ) -> Result<Vec<(Vec<u8>, LargeFileRow)>, StoreError> {
        let sql = format!(
            "{BELOW} SELECT f.directory_id, f.name, f.ino, f.nlink, f.uid, f.allocated, f.size, f.mtime, f.atime
             FROM below b JOIN large_file f ON f.directory_id = b.id
             ORDER BY f.allocated DESC, f.directory_id, f.name LIMIT ?2"
        );
        let mut statement = self.connection.prepare(&sql)?;
        let rows = statement
            .query_map(
                params![top.row.id, i64::try_from(limit).unwrap_or(i64::MAX)],
                |row| {
                    Ok(LargeFileRow {
                        directory_id: row.get(0)?,
                        name: row.get(1)?,
                        ino: unsigned(row.get(2)?),
                        nlink: row.get(3)?,
                        uid: row.get(4)?,
                        allocated: row.get(5)?,
                        size: row.get(6)?,
                        mtime: row.get(7)?,
                        atime: row.get(8)?,
                    })
                },
            )?
            .collect::<Result<Vec<_>, _>>()?;
        rows.into_iter()
            .map(|file| Ok((self.file_path(top, &file)?, file)))
            .collect()
    }

    fn file_path(&self, top: &Listed, file: &LargeFileRow) -> Result<Vec<u8>, StoreError> {
        let mut names = vec![file.name.clone()];
        let mut id = file.directory_id;
        let mut parent = self
            .connection
            .prepare_cached("SELECT parent_id, name FROM directory WHERE id = ?1")?;
        while id != top.row.id {
            let (above, name): (Option<i64>, Vec<u8>) =
                parent.query_row([id], |row| Ok((row.get(0)?, row.get(1)?)))?;
            names.push(name);
            id = above.ok_or(StoreError::Corrupt("directory.parent_id"))?;
        }
        Ok(names
            .iter()
            .rev()
            .fold(top.path.clone(), |path, name| join(&path, name)))
    }

    /// Directories at or below `path` that belong to another filesystem and were not entered.
    pub fn other_filesystems(
        &self,
        root: &RootRow,
        path: &[u8],
    ) -> Result<Vec<Vec<u8>>, StoreError> {
        let ids = self
            .connection
            .prepare_cached("SELECT id FROM directory WHERE root_id = ?1 AND state = 4")?
            .query_map([root.id], |row| row.get(0))?
            .collect::<Result<Vec<i64>, _>>()?;
        let mut above = self
            .connection
            .prepare_cached("SELECT parent_id, name FROM directory WHERE id = ?1")?;
        let mut found = Vec::new();
        for id in ids {
            let mut names: Vec<Vec<u8>> = Vec::new();
            let mut current = Some(id);
            while let Some(id) = current {
                let (parent, name) = above.query_row([id], |row| Ok((row.get(0)?, row.get(1)?)))?;
                current = parent;
                if current.is_some() {
                    names.push(name);
                }
            }
            let full = names
                .iter()
                .rev()
                .fold(root.path.clone(), |path, name| join(&path, name));
            if relative(path, &full).is_some() {
                found.push(full);
            }
        }
        found.sort();
        Ok(found)
    }

    pub fn last_scan(&self, root_id: i64) -> Result<Option<ScanRow>, StoreError> {
        Ok(self
            .connection
            .query_row(
                "SELECT kind, state, started_at_ns, finished_at_ns, report FROM scan
                 WHERE root_id = ?1 AND kind = 'scan' ORDER BY id DESC LIMIT 1",
                [root_id],
                |row| {
                    Ok(ScanRow {
                        kind: row.get(0)?,
                        state: row.get(1)?,
                        started_at_ns: row.get(2)?,
                        finished_at_ns: row.get(3)?,
                        report: row.get(4)?,
                    })
                },
            )
            .optional()?)
    }
}
