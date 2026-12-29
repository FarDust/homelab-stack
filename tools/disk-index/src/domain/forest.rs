//! The directories of one tree in memory, parents always before their children.

use std::collections::{HashMap, HashSet};

use super::facts::{DirState, EntryKind, FileRows, Listing, OwnFacts, SETTLE_NS, measure};
use super::paths::join;

/// Position of a directory in `Forest::nodes`.
pub type Index = u32;

#[derive(Clone, Debug)]
pub struct Node {
    /// Database id, 0 until the row is stored.
    pub id: i64,
    pub parent: Option<Index>,
    pub name: Box<[u8]>,
    pub ino: u64,
    pub mtime_ns: i64,
    /// 0 when unknown: the directory is listed again whatever its times say.
    pub ctime_ns: i64,
    pub uid: Option<u32>,
    pub state: DirState,
    pub own: OwnFacts,
    /// When its entries were measured, 0 for never.
    pub measured_at_ns: i64,
    /// One run was too short to read it. It comes last, so that it cannot keep the others from their turn.
    pub deferred: bool,
    pub children: Vec<Index>,
    pub removed: bool,
    /// Fingerprint of the stored subtree sums, so that only changed rows are written.
    pub stored_sums: Option<u64>,
}

impl Node {
    pub fn pending(parent: Option<Index>, name: Vec<u8>, ino: u64) -> Self {
        Self {
            id: 0,
            parent,
            name: name.into_boxed_slice(),
            ino,
            mtime_ns: 0,
            ctime_ns: 0,
            uid: None,
            state: DirState::Pending,
            own: OwnFacts::default(),
            measured_at_ns: 0,
            deferred: false,
            children: Vec::new(),
            removed: false,
            stored_sums: None,
        }
    }
}

#[derive(Debug)]
pub struct Forest {
    pub nodes: Vec<Node>,
    /// Path of the first node.
    top: Vec<u8>,
    removed_ids: Vec<i64>,
}

/// What applying a listing changed.
#[derive(Debug, Default)]
pub struct Applied {
    pub new_directories: Vec<Index>,
    /// Known directories with a new name.
    pub renamed: Vec<Index>,
    pub rows: FileRows,
}

impl Forest {
    /// `nodes` has the top first and every parent before its children.
    pub fn new(top: Vec<u8>, nodes: Vec<Node>) -> Self {
        let mut forest = Self {
            nodes,
            top,
            removed_ids: Vec::new(),
        };
        for index in 1..forest.nodes.len() {
            if let Some(parent) = forest.nodes[index].parent {
                forest.node_mut(parent).children.push(to_index(index));
            }
        }
        forest
    }

    pub fn node(&self, index: Index) -> &Node {
        &self.nodes[index as usize]
    }

    pub fn node_mut(&mut self, index: Index) -> &mut Node {
        &mut self.nodes[index as usize]
    }

    /// Every directory that still exists.
    pub fn alive(&self) -> impl Iterator<Item = (Index, &Node)> {
        self.nodes
            .iter()
            .enumerate()
            .filter(|(_, node)| !node.removed)
            .map(|(index, node)| (to_index(index), node))
    }

    pub fn path(&self, index: Index) -> Vec<u8> {
        let mut names = Vec::new();
        let mut current = index;
        while current != 0 {
            let node = self.node(current);
            names.push(&node.name);
            current = node.parent.unwrap_or(0);
        }
        names
            .iter()
            .rev()
            .fold(self.top.clone(), |path, name| join(&path, name))
    }

    /// The directory with this path below the top, if it is known.
    pub fn find(&self, names: &[&[u8]]) -> Option<Index> {
        names.iter().try_fold(0, |current, name| {
            self.node(current)
                .children
                .iter()
                .copied()
                .find(|child| !self.node(*child).removed && *self.node(*child).name == **name)
        })
    }

    /// Forgets a directory and everything below it.
    pub fn remove(&mut self, index: Index) {
        let mut todo = vec![index];
        while let Some(current) = todo.pop() {
            let node = self.node_mut(current);
            if node.removed {
                continue;
            }
            node.removed = true;
            todo.append(&mut node.children);
            if node.id != 0 {
                let id = node.id;
                self.removed_ids.push(id);
            }
        }
    }

    pub fn take_removed_ids(&mut self) -> Vec<i64> {
        std::mem::take(&mut self.removed_ids)
    }

    /// A directory that turned out to be another filesystem, or that disappeared: its parent is listed again next time.
    pub fn detach(&mut self, index: Index) -> Option<Index> {
        let parent = self.node(index).parent?;
        self.remove(index);
        self.node_mut(parent).ctime_ns = 0;
        Some(parent)
    }

    /// Keeps the name of a directory that belongs to another filesystem, without anything below it.
    pub fn mark_boundary(&mut self, index: Index, now_ns: i64) {
        for child in std::mem::take(&mut self.node_mut(index).children) {
            self.remove(child);
        }
        let node = self.node_mut(index);
        node.own = OwnFacts::default();
        node.mtime_ns = 0;
        node.ctime_ns = 0;
        node.uid = None;
        node.state = DirState::OtherFilesystem;
        node.measured_at_ns = now_ns;
        node.deferred = false;
    }

    /// Replaces the facts of a directory with a fresh listing and matches its subdirectories to the known ones.
    ///
    /// A subdirectory keeps its record when name and inode agree, or when a name that is gone had the same inode (a
    /// rename in place). Anything else is a new directory, because an inode number is reused after a deletion.
    pub fn apply(
        &mut self,
        index: Index,
        listing: &Listing,
        now_ns: i64,
        is_mount_point: impl Fn(&[u8]) -> bool,
    ) -> Applied {
        let (mut own, rows) = measure(listing, now_ns);
        let old: Vec<Index> = std::mem::take(&mut self.node_mut(index).children)
            .into_iter()
            .filter(|child| !self.node(*child).removed)
            .collect();
        let mut by_name: HashMap<Box<[u8]>, Index> = old
            .iter()
            .map(|child| (self.node(*child).name.clone(), *child))
            .collect();
        let mut children = Vec::new();
        let mut unmatched = Vec::new();
        for entry in &listing.entries {
            if entry.kind != EntryKind::Directory {
                continue;
            }
            if is_mount_point(&entry.name) {
                own.mount_points += 1;
                continue;
            }
            let known = by_name.get(entry.name.as_slice()).copied();
            match known {
                Some(child) if self.node(child).ino == entry.ino => {
                    by_name.remove(entry.name.as_slice());
                    children.push(child);
                }
                _ => unmatched.push(entry),
            }
        }
        let mut by_ino: HashMap<u64, Index> = by_name
            .into_values()
            .map(|child| (self.node(child).ino, child))
            .collect();
        let mut new_directories = Vec::new();
        let mut renamed = Vec::new();
        for entry in unmatched {
            if let Some(child) = by_ino.remove(&entry.ino) {
                self.node_mut(child).name = entry.name.clone().into_boxed_slice();
                children.push(child);
                renamed.push(child);
                continue;
            }
            let child = to_index(self.nodes.len());
            self.nodes
                .push(Node::pending(Some(index), entry.name.clone(), entry.ino));
            children.push(child);
            new_directories.push(child);
        }
        let kept: HashSet<Index> = children.iter().copied().collect();
        for child in old {
            if !kept.contains(&child) {
                self.remove(child);
            }
        }
        let node = self.node_mut(index);
        node.children = children;
        node.own = own;
        node.ino = listing.dir.ino;
        node.uid = Some(listing.dir.uid);
        node.mtime_ns = listing.dir.mtime_ns;
        node.ctime_ns = if listing.dir.ctime_ns >= now_ns - SETTLE_NS {
            0
        } else {
            listing.dir.ctime_ns
        };
        node.state = DirState::Listed;
        node.measured_at_ns = now_ns;
        node.deferred = false;
        Applied {
            new_directories,
            renamed,
            rows,
        }
    }
}

fn to_index(position: usize) -> Index {
    Index::try_from(position).expect("an index holds fewer than 2^32 directories")
}
