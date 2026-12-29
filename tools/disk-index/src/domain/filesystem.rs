//! Which filesystem a root lies on, in terms that survive a restart.

/// Device numbers are not part of it: they change with a restart.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Filesystem {
    /// `ext4`, `btrfs`, `tmpfs` and so on.
    pub kind: String,
    /// Absent for filesystems without a block device, or when the system does not say.
    pub uuid: Option<String>,
    /// The mounted device or share.
    pub source: Vec<u8>,
    pub mount_point: Vec<u8>,
    /// The part of the filesystem that is mounted there: `/`, or a subvolume or a bind-mounted directory.
    pub mounted_tree: Vec<u8>,
}

impl Filesystem {
    /// The mount point counts too: when a disk is not mounted, the filesystem of the directory above shows through, and
    /// that can be of the same type and source.
    pub fn is_same(&self, other: &Self) -> bool {
        let same_device = match (&self.uuid, &other.uuid) {
            (Some(own), Some(theirs)) => own == theirs,
            _ => self.source == other.source,
        };
        same_device
            && self.kind == other.kind
            && self.mount_point == other.mount_point
            && self.mounted_tree == other.mounted_tree
    }

    pub fn describe(&self) -> String {
        let text = |bytes: &[u8]| String::from_utf8_lossy(bytes).into_owned();
        let id = match &self.uuid {
            Some(uuid) => format!("UUID {uuid}"),
            None => text(&self.source),
        };
        format!(
            "{} {id} (tree {}) mounted at {}",
            self.kind,
            text(&self.mounted_tree),
            text(&self.mount_point)
        )
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn disk() -> Filesystem {
        Filesystem {
            kind: "ext4".to_owned(),
            uuid: Some("a".to_owned()),
            source: b"/dev/sdb1".to_vec(),
            mount_point: b"/mnt/disk".to_vec(),
            mounted_tree: b"/".to_vec(),
        }
    }

    #[test]
    fn a_disk_with_another_device_name_is_the_same() {
        let renamed = Filesystem {
            source: b"/dev/sdc1".to_vec(),
            ..disk()
        };
        assert!(disk().is_same(&renamed));
    }

    #[test]
    fn another_disk_mount_point_type_or_tree_is_not() {
        let others = [
            Filesystem {
                uuid: Some("b".to_owned()),
                ..disk()
            },
            Filesystem {
                mount_point: b"/".to_vec(),
                ..disk()
            },
            Filesystem {
                kind: "xfs".to_owned(),
                ..disk()
            },
            Filesystem {
                mounted_tree: b"/old".to_vec(),
                ..disk()
            },
        ];
        for other in others {
            assert!(!disk().is_same(&other), "{}", other.describe());
        }
    }

    #[test]
    fn without_a_uuid_the_source_decides() {
        let unknown = Filesystem {
            uuid: None,
            ..disk()
        };
        assert!(disk().is_same(&unknown));
        let other = Filesystem {
            source: b"/dev/sdc1".to_vec(),
            ..unknown
        };
        assert!(!disk().is_same(&other));
    }
}
