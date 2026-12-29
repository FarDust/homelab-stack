-- Tables are private to the tool and may change with user_version. The v_* views are the read interface.

CREATE TABLE root (
    id INTEGER PRIMARY KEY,
    path BLOB NOT NULL UNIQUE,
    dev INTEGER NOT NULL,
    -- The structure pass that is under way, 0 when none is.
    pass_started_at_ns INTEGER NOT NULL DEFAULT 0,
    -- Known directories with an inode below this one were compared in that pass. Kept as text: inodes are unsigned.
    pass_cursor TEXT NOT NULL DEFAULT '0',
    -- Start of the last finished pass: every name added, removed or renamed before it is in the index.
    structure_as_of_ns INTEGER NOT NULL DEFAULT 0,
    -- The filesystem that held the root at the last scan, NULL before the first one.
    fs_kind TEXT,
    fs_uuid TEXT,
    fs_source BLOB,
    fs_mount_point BLOB,
    fs_mounted_tree BLOB,
    -- Since when the root could not be found on that filesystem, 0 when the last attempt found it.
    unavailable_since_ns INTEGER NOT NULL DEFAULT 0
) STRICT;

CREATE TABLE directory (
    id INTEGER PRIMARY KEY,
    root_id INTEGER NOT NULL,
    parent_id INTEGER,
    name BLOB NOT NULL,
    ino INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    ctime_ns INTEGER NOT NULL,
    uid INTEGER,
    state INTEGER NOT NULL,
    measured_at_ns INTEGER NOT NULL,
    own_allocated INTEGER NOT NULL,
    own_apparent INTEGER NOT NULL,
    own_files INTEGER NOT NULL,
    own_newest_mtime INTEGER NOT NULL,
    own_newest_atime INTEGER NOT NULL,
    own_newest_atime_outside_git INTEGER NOT NULL,
    own_owner INTEGER,
    own_mount_points INTEGER NOT NULL,
    own_sockets INTEGER NOT NULL,
    own_unreadable INTEGER NOT NULL,
    -- 1 when a run was too short to read it: it is read after all others.
    deferred INTEGER NOT NULL,
    -- Sums over the subtree, NULL until the scan that found the directory ends.
    allocated INTEGER,
    apparent INTEGER,
    reclaimable INTEGER,
    files INTEGER,
    directories INTEGER,
    newest_mtime INTEGER,
    newest_atime INTEGER,
    newest_atime_outside_git INTEGER,
    owner INTEGER,
    mount_points INTEGER,
    sockets INTEGER,
    unreadable INTEGER,
    missing INTEGER,
    oldest_measured_at_ns INTEGER,
    -- Rule that keeps the tree, 0 for none, and the root, folder or file that decides it.
    protection INTEGER NOT NULL DEFAULT 0,
    protected_by BLOB
) STRICT;
CREATE INDEX directory_parent ON directory (parent_id, name);
CREATE INDEX directory_other_filesystem ON directory (root_id) WHERE state = 4;

-- Names of inodes with more than one name, per directory.
CREATE TABLE hard_link (
    directory_id INTEGER NOT NULL,
    ino INTEGER NOT NULL,
    links_here INTEGER NOT NULL,
    nlink INTEGER NOT NULL,
    allocated INTEGER NOT NULL,
    size INTEGER NOT NULL,
    PRIMARY KEY (directory_id, ino)
) STRICT, WITHOUT ROWID;

-- Inodes with one name, per directory: sorted, as differences in LEB128. Finds the directory whose file got a second
-- name elsewhere.
CREATE TABLE single_link (
    directory_id INTEGER PRIMARY KEY,
    inodes BLOB NOT NULL
) STRICT;

-- For each hint about protected files, the first name in the directory that gives it.
CREATE TABLE protected_name (
    directory_id INTEGER NOT NULL,
    hint INTEGER NOT NULL,
    name BLOB NOT NULL,
    PRIMARY KEY (directory_id, hint)
) STRICT, WITHOUT ROWID;

CREATE TABLE large_file (
    directory_id INTEGER NOT NULL,
    name BLOB NOT NULL,
    ino INTEGER NOT NULL,
    nlink INTEGER NOT NULL,
    uid INTEGER NOT NULL,
    allocated INTEGER NOT NULL,
    size INTEGER NOT NULL,
    mtime INTEGER NOT NULL,
    atime INTEGER NOT NULL,
    PRIMARY KEY (directory_id, name)
) STRICT, WITHOUT ROWID;

CREATE TABLE scan (
    id INTEGER PRIMARY KEY,
    root_id INTEGER NOT NULL,
    kind TEXT NOT NULL,
    -- running, complete, partial or failed. A running row of a dead process is an interrupted scan.
    state TEXT NOT NULL,
    started_at_ns INTEGER NOT NULL,
    updated_at_ns INTEGER NOT NULL,
    finished_at_ns INTEGER,
    boot_id TEXT NOT NULL,
    pid INTEGER NOT NULL,
    process_started INTEGER NOT NULL,
    disks TEXT NOT NULL,
    -- The counters of the finished scan, as in the JSON answer.
    report TEXT
) STRICT;
CREATE INDEX scan_root ON scan (root_id, id);

CREATE TABLE docker_size (
    object TEXT NOT NULL,
    id TEXT NOT NULL,
    size INTEGER NOT NULL,
    shared INTEGER,
    observed_at INTEGER NOT NULL,
    PRIMARY KEY (object, id)
) STRICT, WITHOUT ROWID;

CREATE VIEW v_root AS
SELECT r.id AS root_id, r.path, r.dev AS device, r.structure_as_of_ns / 1000000000 AS structure_as_of,
    r.pass_started_at_ns != 0 AS pass_open, d.id AS directory_id, r.fs_kind AS filesystem_type,
    r.fs_uuid AS filesystem_uuid, r.fs_mount_point AS mount_point,
    NULLIF(r.unavailable_since_ns, 0) / 1000000000 AS unavailable_since
FROM root r LEFT JOIN directory d ON d.root_id = r.id AND d.parent_id IS NULL;

CREATE VIEW v_directory AS
SELECT d.id AS directory_id, d.parent_id, d.root_id, d.name, r.dev AS device, d.ino AS inode,
    d.mtime_ns, NULLIF(d.ctime_ns, 0) AS ctime_ns, d.uid AS owner_uid,
    CASE d.state WHEN 0 THEN 'pending' WHEN 1 THEN 'listed' WHEN 2 THEN 'denied' WHEN 3 THEN 'failed'
        ELSE 'other_filesystem' END AS state,
    d.own_allocated AS own_allocated_bytes, d.allocated AS allocated_bytes, d.apparent AS apparent_bytes,
    CASE WHEN d.protection = 0 AND d.missing + d.unreadable = 0 AND d.state = 1 THEN d.reclaimable END AS reclaimable_bytes,
    CASE WHEN d.protection != 0 THEN 'protected' WHEN d.missing + d.unreadable = 0 AND d.state = 1 THEN 'none_found'
        ELSE 'unknown' END AS protection,
    CASE d.protection WHEN 1 THEN 'protected_root' WHEN 2 THEN 'model_folder' WHEN 3 THEN 'model_weights'
        WHEN 4 THEN 'world_or_save' END AS protection_rule,
    d.protected_by, d.files, d.directories, d.files + d.directories AS entries,
    NULLIF(d.newest_mtime, 0) AS newest_mtime, NULLIF(d.newest_atime, 0) AS newest_atime,
    NULLIF(d.newest_atime_outside_git, 0) AS newest_atime_outside_git,
    CASE WHEN d.owner = -1 THEN 0 WHEN d.missing + d.unreadable > 0 THEN NULL ELSE 1 END AS single_owner,
    d.mount_points, d.sockets, d.unreadable AS unreadable_entries, d.missing AS missing_directories,
    COALESCE(d.missing + d.unreadable = 0 AND d.state = 1, 0) AS complete,
    NULLIF(d.measured_at_ns, 0) / 1000000000 AS measured_at,
    NULLIF(d.oldest_measured_at_ns, 0) / 1000000000 AS files_measured_since,
    r.structure_as_of_ns / 1000000000 AS structure_as_of,
    NULLIF(r.unavailable_since_ns, 0) / 1000000000 AS root_unavailable_since
FROM directory d JOIN root r ON r.id = d.root_id;

-- Full paths. It walks from each root, so filter on root_id, or use `disk-index query` for one path.
CREATE VIEW v_directory_path AS
WITH RECURSIVE tree (directory_id, root_id, path) AS (
    SELECT d.id, d.root_id, r.path FROM root r JOIN directory d ON d.root_id = r.id AND d.parent_id IS NULL
    UNION ALL
    SELECT d.id, d.root_id,
        CAST(CASE WHEN t.path = X'2F' THEN X'2F' || d.name ELSE t.path || X'2F' || d.name END AS BLOB)
    FROM tree t JOIN directory d ON d.parent_id = t.directory_id
)
SELECT directory_id, root_id, path FROM tree;

CREATE VIEW v_large_file AS
SELECT directory_id, name, ino AS inode, nlink AS links, uid AS owner_uid, allocated AS allocated_bytes,
    size AS size_bytes, mtime, atime
FROM large_file;

CREATE VIEW v_docker_size AS
SELECT object, id, size AS size_bytes, shared AS shared_bytes, observed_at FROM docker_size;

CREATE VIEW v_scan AS
SELECT id AS scan_id, root_id, kind, state, started_at_ns / 1000000000 AS started_at,
    finished_at_ns / 1000000000 AS finished_at, report
FROM scan;
