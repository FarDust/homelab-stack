//! Adds a tree up, from the leaves to the top, with every inode counted once per subtree.
//!
//! An inode with several names lies in several directories. It must add its blocks once to each directory above any of
//! its names. Counting it at every name and taking it off again where two neighbouring names (in depth-first order)
//! meet gives exactly that for all subtrees at once.

use std::hash::{DefaultHasher, Hash, Hasher};

use super::facts::{GIT_DIRECTORY, HardLink, Owner};
use super::forest::{Forest, Index};
use super::paths::join;
use super::protection::{Hint, Protected, protected_path};

/// Sums over a directory and everything below it. Times are whole seconds, 0 when there is none.
#[derive(Clone, Debug, Default, PartialEq, Eq, Hash)]
pub struct Rollup {
    pub allocated: i64,
    pub apparent: i64,
    /// Blocks that become free when the whole tree goes: without inodes that also have a name outside it. 0 when the
    /// tree is protected.
    pub reclaimable: i64,
    pub files: i64,
    /// Directories below this one.
    pub directories: i64,
    pub newest_mtime: i64,
    pub newest_atime: i64,
    pub newest_atime_outside_git: i64,
    pub owner: Owner,
    pub mount_points: i64,
    pub sockets: i64,
    pub unreadable: i64,
    /// Directories whose entries are unknown or could not be read again.
    pub missing: i64,
    /// Oldest measurement in the tree, 0 when nothing was measured.
    pub oldest_measured_at_ns: i64,
    /// Why this tree must stay: its own path, or something it holds.
    pub protection: Option<Protected>,
}

impl Rollup {
    pub fn fingerprint(&self) -> u64 {
        let mut hasher = DefaultHasher::new();
        self.hash(&mut hasher);
        hasher.finish()
    }

    fn add_child(&mut self, child: &Self, is_git_directory: bool) {
        self.allocated += child.allocated;
        self.apparent += child.apparent;
        self.reclaimable += child.reclaimable;
        self.files += child.files;
        self.directories += child.directories + 1;
        self.newest_mtime = self.newest_mtime.max(child.newest_mtime);
        self.newest_atime = self.newest_atime.max(child.newest_atime);
        if !is_git_directory {
            self.newest_atime_outside_git = self
                .newest_atime_outside_git
                .max(child.newest_atime_outside_git);
        }
        self.owner = self.owner.merge(child.owner);
        self.mount_points += child.mount_points;
        self.sockets += child.sockets;
        self.unreadable += child.unreadable;
        self.missing += child.missing;
        self.oldest_measured_at_ns = match (self.oldest_measured_at_ns, child.oldest_measured_at_ns)
        {
            (0, other) | (other, 0) => other,
            (a, b) => a.min(b),
        };
    }
}

/// One result per position in `forest.nodes`; removed directories keep the default. `links` is reordered.
pub fn roll_up(
    forest: &Forest,
    links: &mut [(Index, HardLink)],
    hints: &[(Index, Hint, Vec<u8>)],
) -> Vec<Rollup> {
    let mut sums = vec![Rollup::default(); forest.nodes.len()];
    for (index, node) in forest.alive() {
        let own = &node.own;
        sums[index as usize] = Rollup {
            allocated: own.allocated,
            apparent: own.apparent,
            reclaimable: own.allocated,
            files: own.files,
            directories: 0,
            newest_mtime: own.newest_mtime,
            newest_atime: own.newest_atime,
            newest_atime_outside_git: own.newest_atime_outside_git,
            owner: own.owner,
            mount_points: own.mount_points,
            sockets: own.sockets,
            unreadable: own.unreadable,
            missing: i64::from(!node.state.is_complete()),
            oldest_measured_at_ns: node.measured_at_ns,
            protection: None,
        };
    }
    if !links.is_empty() {
        add_links(forest, links, &mut sums);
    }
    for index in (1..forest.nodes.len()).rev() {
        let node = &forest.nodes[index];
        let Some(parent) = node.parent.filter(|_| !node.removed) else {
            continue;
        };
        // A parent has a lower position than its children.
        let (above, below) = sums.split_at_mut(index);
        above[parent as usize].add_child(&below[0], *node.name == *GIT_DIRECTORY);
    }
    protect(forest, hints, &mut sums);
    sums
}

/// A tree is protected by its path, or by a protected file or folder anywhere in it. Nothing of it counts as free space.
fn protect(forest: &Forest, hints: &[(Index, Hint, Vec<u8>)], sums: &mut [Rollup]) {
    for (index, _) in forest.alive() {
        sums[index as usize].protection = protected_path(&forest.path(index));
    }
    let by_path: Vec<bool> = sums.iter().map(|sum| sum.protection.is_some()).collect();
    // The lowest path of several, so that the answer does not depend on the order of the scan.
    let offer = |sums: &mut [Rollup], index: Index, found: Protected| {
        let known = &mut sums[index as usize].protection;
        if !by_path[index as usize] && known.as_ref().is_none_or(|known| found.path < known.path) {
            *known = Some(found);
        }
    };
    for (index, hint, name) in hints {
        let folder = forest.path(*index);
        if let Some(rule) = hint.decide(&folder) {
            let path = join(&folder, name).into();
            offer(sums, *index, Protected { rule, path });
        }
    }
    for index in (0..forest.nodes.len()).rev() {
        let node = &forest.nodes[index];
        let Some(found) = sums[index].protection.clone().filter(|_| !node.removed) else {
            continue;
        };
        sums[index].reclaimable = 0;
        if let Some(parent) = node.parent {
            offer(sums, parent, found);
        }
    }
}

fn add_links(forest: &Forest, links: &mut [(Index, HardLink)], sums: &mut [Rollup]) {
    let places = Places::new(forest);
    links.sort_unstable_by_key(|(index, link)| (link.ino, places.order[*index as usize]));
    for names in links.chunk_by(|a, b| a.1.ino == b.1.ino) {
        // The same inode can be measured at two moments; the largest figure is the careful one.
        let allocated = names.iter().map(|(_, l)| l.allocated).max().unwrap_or(0);
        let size = names.iter().map(|(_, l)| l.size).max().unwrap_or(0);
        for (index, _) in names {
            sums[*index as usize].allocated += allocated;
            sums[*index as usize].apparent += size;
        }
        for pair in names.windows(2) {
            let meet = places.meet(forest, pair[0].0, pair[1].0) as usize;
            sums[meet].allocated -= allocated;
            sums[meet].apparent -= size;
        }
        let found: i64 = names.iter().map(|(_, l)| l.links_here).sum();
        let nlink = names.iter().map(|(_, l)| l.nlink).max().unwrap_or(0);
        if found >= nlink {
            let meet = places.meet(forest, names[0].0, names[names.len() - 1].0) as usize;
            sums[meet].reclaimable += allocated;
        }
    }
}

/// Depth-first order and depth of every directory.
struct Places {
    order: Vec<u32>,
    depth: Vec<u32>,
}

impl Places {
    fn new(forest: &Forest) -> Self {
        let mut places = Self {
            order: vec![0; forest.nodes.len()],
            depth: vec![0; forest.nodes.len()],
        };
        let mut todo: Vec<Index> = vec![0];
        let mut next = 0;
        while let Some(index) = todo.pop() {
            places.order[index as usize] = next;
            next += 1;
            for child in &forest.node(index).children {
                if !forest.node(*child).removed {
                    places.depth[*child as usize] = places.depth[index as usize] + 1;
                    todo.push(*child);
                }
            }
        }
        places
    }

    /// The deepest directory above (or equal to) both.
    fn meet(&self, forest: &Forest, mut a: Index, mut b: Index) -> Index {
        while a != b {
            if self.depth[a as usize] < self.depth[b as usize] {
                std::mem::swap(&mut a, &mut b);
            }
            a = forest.node(a).parent.unwrap_or(0);
        }
        a
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::domain::facts::{DirState, OwnFacts};
    use crate::domain::forest::Node;

    fn node(parent: Option<Index>, name: &str, allocated: i64) -> Node {
        let mut node = Node::pending(parent, name.into(), 1);
        node.state = DirState::Listed;
        node.measured_at_ns = 10;
        node.own = OwnFacts {
            allocated,
            newest_atime: allocated,
            newest_atime_outside_git: allocated,
            ..OwnFacts::default()
        };
        node
    }

    fn link(ino: u64, links_here: i64, nlink: i64) -> HardLink {
        HardLink {
            ino,
            links_here,
            nlink,
            allocated: 100,
            size: 90,
        }
    }

    /// top(0) -> a(1) -> b(2), a -> c(3), top -> d(4)
    fn forest() -> Forest {
        Forest::new(
            b"/t".to_vec(),
            vec![
                node(None, "", 1),
                node(Some(0), "a", 1),
                node(Some(1), "b", 1),
                node(Some(1), "c", 1),
                node(Some(0), "d", 1),
            ],
        )
    }

    #[test]
    fn an_inode_counts_once_in_every_directory_above_its_names() {
        let mut links = vec![(2, link(7, 1, 3)), (3, link(7, 1, 3)), (4, link(7, 1, 3))];
        let sums = roll_up(&forest(), &mut links, &[]);
        let allocated: Vec<i64> = sums.iter().map(|s| s.allocated).collect();
        assert_eq!(allocated, [105, 103, 101, 101, 101]);
        // Only the top holds all three names, so only its removal frees the blocks.
        let reclaimable: Vec<i64> = sums.iter().map(|s| s.reclaimable).collect();
        assert_eq!(reclaimable, [105, 3, 1, 1, 1]);
    }

    #[test]
    fn a_name_outside_the_tree_keeps_the_blocks() {
        let mut links = vec![(2, link(7, 2, 3))];
        let sums = roll_up(&forest(), &mut links, &[]);
        assert_eq!((sums[0].allocated, sums[0].reclaimable), (105, 5));
    }

    #[test]
    fn a_pending_directory_makes_everything_above_it_incomplete() {
        let mut forest = forest();
        forest.node_mut(3).state = DirState::Pending;
        let sums = roll_up(&forest, &mut [], &[]);
        let missing: Vec<i64> = sums.iter().map(|s| s.missing).collect();
        assert_eq!(missing, [1, 1, 0, 1, 0]);
    }

    #[test]
    fn a_protected_file_keeps_every_tree_above_it_and_no_other() {
        let hints = [(2, Hint::Weights, b"m.gguf".to_vec())];
        let sums = roll_up(&forest(), &mut [], &hints);
        let kept: Vec<bool> = sums.iter().map(|s| s.protection.is_some()).collect();
        assert_eq!(kept, [true, true, true, false, false]);
        let reclaimable: Vec<i64> = sums.iter().map(|s| s.reclaimable).collect();
        assert_eq!(reclaimable, [0, 0, 0, 1, 1]);
        let found = sums[0].protection.as_ref().unwrap();
        assert_eq!(&*found.path, b"/t/a/b/m.gguf");
    }

    #[test]
    fn reads_of_git_metadata_do_not_count_above_the_git_directory() {
        let mut nodes = vec![node(None, "", 1), node(Some(0), ".git", 9)];
        nodes[1].own.newest_atime = 9;
        let sums = roll_up(&Forest::new(b"/t".to_vec(), nodes), &mut [], &[]);
        assert_eq!(
            (sums[0].newest_atime, sums[0].newest_atime_outside_git),
            (9, 1)
        );
        assert_eq!(sums[1].newest_atime_outside_git, 9);
    }
}
