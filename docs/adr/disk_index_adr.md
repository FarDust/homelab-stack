# ADR: One disk scanner with a persistent index

Date: 2026-12-29 22:00 UTC

## Context

Cleaners on the build worker walk whole trees each time they plan. `node-retention plan` reads every entry of its trees
with `scandir` and `lstat`. One volume there has about 1.05 million inodes and `/` about 2.0 million, on a slow disk. One
plan read 355 MB in random order during 395 s, kept the disk at 99 % and made CI jobs wait. Almost nothing had changed
since the plan before it.

The owner's requirements: well-known libraries, an index, and Rust.

## Existing tools

Checked on 2026-12-29 in the documentation and source of the current releases.

| Tool | Stars | Stored result | Incremental refresh per directory | atime, owner, inode, device, scan time per directory |
|---|---|---|---|---|
| dust 1.2.8 | 12,902 | none; JSON output of one run | no | no |
| dua-cli 3.2.0 | 6,620 | snapshot export and import | no | no |
| gdu 6.0.0 | 6,312 | `--db` with SQLite or BadgerDB | no | no |

gdu is the closest. Its README says: "Without `-r`, `--db` always scans and replaces what the database held", and `-r`
"reads saved data, does not run analysis again". So a run is either a full walk or an old picture, never an update. Its
SQLite table (`pkg/analyze/sqlite_storage.go`) holds `name`, `is_dir`, `size`, `usage`, `mtime`, `item_count`, a link
inode and a flag for every file and directory: no atime, owner, device, change time or scan time, and one row per file.

None gives a persistent index that is refreshed per directory, so we build one.

## Decision

`tools/disk-index` is a Rust program with one scanner, one SQLite index file and typed answers. It never deletes anything
in the scanned trees. Retention policy stays in the consumers. Linking it into `node-retention` is a separate change.

### What an unchanged directory proves

The change time (`ctime`) and modification time of a directory change when an entry is added, removed or renamed in it.
They do **not** change when an existing file grows, shrinks, is read, or gets another owner. A tool can set the
modification time back (`rsync -a`, `tar`), but not the change time. So:

- Inode, `mtime` and `ctime` all equal: the **names** in this directory are the known ones. It is not listed again.
- The sizes and times of its files can still be old.
- A directory whose change time lies within two seconds of its listing could change again without a new timestamp. Its
  change time is stored as unknown and the next scan lists it again.
- A directory that holds a mount point is always listed again: a mount that ends changes no time.

Every answer therefore has two ages, `structure_as_of` and `files_measured_since`, and names the kind of staleness. Two
things bound the second age: each scan also measures again the 5 % of the directories measured longest ago
(`--reverify-percent`), so 20 scans cover everything, and `refresh --path` measures a whole tree now. A consumer checks a
candidate live before it deletes; the index only finds candidates.

### A scan

1. Compare every known directory with one stat call, in inode order, because that is the order on disk. List the changed
   ones.
2. List directories nobody listed yet, until none is left.
3. Measure the share of unchanged directories again.

A new hard link needs one more step between 2 and 3. It changes the directory that gets the name, not the one that already
holds the file, so the file would count in both. When an inode has more names than the index knows, the directory that
holds it under one name is looked up in the index and measured again.

Then the sums of all subtrees are computed in memory and published in one transaction, so a reader never sees half of
them. The work of steps 1 to 3 is stored every five seconds. After a crash or an exhausted budget the next scan goes on:
the position of step 1 and the unlisted directories are in the index. A directory that a run could not finish is marked
and read after all others, so that one huge directory does not stop the rest. `structure_as_of` is the *start* of the pass, also
when the pass took several runs; a pass older than 24 hours starts again.

walkdir's `cursor` module opens and reads directories. The order of the visits comes from the index, which no recursive
walker supports: it is what makes a scan skip, stop and go on. Directories are opened with `openat2` and
`RESOLVE_NO_SYMLINKS`, so a link that replaces a directory during the scan is not followed, and with `O_NOATIME` where
the kernel allows it, so the scan does not write read times.

The scan stays on one filesystem. Mount points come from `/proc/self/mountinfo` and are not touched at all, because a stat
call on a dead network mount can hang. They are counted.

### Filesystem boundaries

A btrfs subvolume has a device number of its own and no line in `mountinfo`. It is recognised when it is opened, before
its entries are read. It is **not entered**: its inode numbers repeat those of its parent, which would break the hard-link
count, and snapshots share their blocks, so adding them up would report space that is not used. Leaving it out in silence
would call a tree complete that is not. So the directory stays in the index as `other_filesystem`, every tree above it is
`partial`, and `skipped_filesystems` names it. It can be a root of its own.

### Identity of a root

An unmounted disk leaves an empty directory. Compared with the index that looks like a tree whose files were all deleted.
The index therefore records where each root lies: filesystem type, UUID, source, mount point and mounted tree, from
`mountinfo` and `/dev/disk/by-uuid`. Device numbers change with a restart, so they do not count. Without a UUID on both
sides the source decides. The mount point counts as well, because the filesystem that shows through can have the same type
and source, as with two `tmpfs`.

- When the identity differs, or the root is gone, nothing is changed. The root is marked, its answers are `stale` with
  `root_unavailable`, and the run ends with an error that names both filesystems.
- The root is compared again before every write (one stat call), because a disk can go away during a scan.
- Replacing the index needs `--accept-new-filesystem`, a decision of the caller.
- The first scan has nothing to compare with. A mount point that was empty then is refused once the disk is there, which
  shows the mistake.

### Protected data

`reclaimable_bytes` invites a reader to sort by it. So data that no rule may remove has none, and says why. The rules are
those of `node-retention` (`domain/protection.py`): protected roots with the media library, Docker data and game servers,
model folders, weight files, game worlds and saves. A tree is protected when its path says so or when it holds any of
these. Each name is checked before hard links are merged, so a second name of a file counts.

- A tree that was not read in full is `unknown`, not free: the unread part can hold protected data.
- The decision depends on names of folders above the file, and those can change while the directory of the file does not.
  The index stores what the file name and size say, and the folders are applied each time the sums are computed.
- Some rules start at 10 MiB. A file that grows past that in place is seen when it is measured again, like any growth.
- The two implementations are in two languages. `tools/shared/protection_cases.json` is one list of cases for both. CI
  runs it through both, and fails when an entry of the Python lists has no case.
- Protected paths that a caller adds in its own settings are not known here. The caller applies them.

### Sums

- `allocated_bytes` counts blocks, so a sparse file is right, and each inode once per subtree. An inode with several names
  is added at each name and taken off where two neighbouring names meet, which is right for every directory above them.
- `reclaimable_bytes` leaves out inodes that also have a name outside the tree. This is what a removal can free. Summing
  hard-linked caches by name misled `node-retention` before. It is absent for protected and for unread data.
- Directories do not count for `newest_atime`, since a listing changes it. `newest_atime_outside_git` leaves out git's own
  files, as `node-retention` does.
- A timestamp in the future is replaced by the change time.

### File rows

There are no rows for ordinary files. An unchanged directory is taken over as a whole and a changed one is measured as a
whole, so sums per directory are enough. Two exceptions, both small: names of inodes with several links, without which no
subtree could count them once, and files with 64 MiB or more, because people ask for those by name. At most five file
names per directory are kept as well, one for each kind of hint about protected data. For the hard-link step
each directory also keeps the inode numbers of its other files as one compressed list, not as rows.

### Cost

The process sets nice 19 and the idle I/O class itself. The idle class needs an I/O scheduler with classes, so the limit
that always works is `--max-iops`: filesystem calls per second, an upper bound for metadata reads. `--max-seconds` and
`--max-calls` end a run early with a partial result that says what is missing.

One scan runs per disk. A claim is a row written in one SQLite transaction with the process id, its start time and the
boot id. A second scan gets exit code 12 at once and nobody waits. A claim whose process is gone is taken over. "Disk"
means the physical disks below the volume (`/sys/dev/block/*/slaves`), since two logical volumes on one disk share its
heads. The rule holds within one index file and one process namespace.

### Interface

`disk-index <command> --json` prints one document of `tools/disk-index/schema/disk-index.v1.schema.json`, generated from
the Rust types and checked in CI with an independent validator. Exit codes: 0 complete, 1 error, 2 wrong command line, 10
partial, 11 stale, 12 already running. A path has a base64 form, because names need not be UTF-8. SQL readers use the
`v_*` views; the tables are private. Two consumers are planned: `node-retention` and a second one that shows usage per
folder.

The index uses write-ahead logging, so readers never wait for a scan. The log files stay after closing, because a reader
without write access to the directory cannot create them.

### PostgreSQL

`export --json` gives one element of `roots` per indexed root. The program connects to no database. A collector can store
the elements in this table:

```sql
CREATE TABLE disk_index_root_summary (
    host text NOT NULL,
    root_path_base64 text NOT NULL,       -- root.path.base64
    root_path text,                       -- root.path.text, NULL when not UTF-8
    exported_at timestamptz NOT NULL,     -- to_timestamp(generated_at)
    structure_as_of timestamptz,          -- root.staleness.structure_as_of
    files_measured_since timestamptz,     -- root.staleness.files_measured_since
    unavailable_since timestamptz,        -- root.staleness.unavailable_since
    complete boolean NOT NULL,            -- root.complete
    protection text NOT NULL,             -- root.protection.state
    missing_directories bigint NOT NULL,  -- root.missing_directories
    allocated_bytes bigint,               -- root.sums.*, NULL before the first scan ends
    apparent_bytes bigint,
    reclaimable_bytes bigint,             -- NULL when protected or not read in full
    files bigint,
    directories bigint,
    last_scan jsonb,                      -- last_scan with its counters
    schema_version text NOT NULL,
    PRIMARY KEY (host, root_path_base64, exported_at)
);
```

### Docker sizes

Docker computes image and container sizes itself, and asking it is expensive too. `docker-sizes put` stores one complete
answer that a caller already has, keyed by object kind and id, and `list` returns it with its age. The scanner does not
call Docker.

### Platform

All system calls are in `src/adapters/platform`. Linux is implemented. On another system the crate compiles and answers
`Unsupported`. Windows is a later step.

## Libraries

The bar is more than 1,000 GitHub stars or a provider with a high reputation. Stars as of 2026-12-29.

| Crate | Use | Stars | Provider | Licence |
|---|---|---|---|---|
| walkdir 3.1 | opening and reading directories | 1,618 | BurntSushi | Unlicense or MIT |
| rusqlite 0.44 | index file, bundled SQLite | 4,639 | rusqlite | MIT |
| clap 4.6 | command line | 17,083 | clap-rs | MIT or Apache-2.0 |
| serde 1.0, serde_json 1.0 | JSON | 11,325 and 5,773 | serde-rs | MIT or Apache-2.0 |
| schemars 1.2 | JSON Schema from the types | 1,445 | GREsau | MIT |
| rustix 1.1 | `openat2`, stat, nice, umask | 2,220 | Bytecode Alliance | Apache-2.0 or MIT |
| libc 0.2 | `ioprio_set`, which rustix lacks | 2,669 | rust-lang | MIT or Apache-2.0 |
| thiserror 2.0 | error types | 5,709 | dtolnay | MIT or Apache-2.0 |
| base64ct 1.8 | base64 of paths | 354 | RustCrypto, by reputation | Apache-2.0 or MIT |
| tempfile 3.27 (tests) | temporary trees | 1,484 | Stebalien | MIT or Apache-2.0 |

Not chosen: jwalk (archived, 292 stars); the `base64` crate (750 stars, one maintainer) in favour of RustCrypto's; the
`jsonschema` crate (850 stars) in favour of the Python validator in CI.

## Measurements

`tools/disk-index/bench/bench.py` runs in CI on a generated tree of 200,000 inodes: 20,000 directories with nine files
each. The calls are counted by `strace`, not by the program. Result of 2026-12-29 on a hosted runner:

| Run | stat | getdents64 | open | Total |
|---|---|---|---|---|
| First scan | 200,047 | 40,000 | 20,014 | 260,061 |
| Second scan, nothing changed, no share | 20,031 | 0 | 10 | 20,041 (7.7 %) |
| Second scan with the default 5 % share | 30,031 | 2,000 | 1,010 | 33,041 (12.7 %) |

The index took 4.2 MB: 210 bytes per directory, or 20 MiB per million inodes. With one more row per file it would be
88 MiB per million inodes. By the same rate 3 million inodes need about 60 MiB; that is a projection, not a measurement.
The size follows the number of directories, the length of their names and how scattered the inode numbers are. The
generated tree has ten inodes per directory and inode numbers close together, so a real tree can need more.

CI fails when a second scan needs more than 15 % of the calls of the first one. Time and disk reads on the slow disk of
the build worker are not measured yet.

## Alternatives

- **gdu with `--db` on a timer.** One full walk per run and no atime or owner. It moves the load, it does not remove it.
- **fanotify or inotify.** Would report growth in place too. It needs a daemon that never misses an event, a watch per
  directory or a privileged mark, and a full scan after each gap. Too much for a cache.
- **One row per file.** Allows single stat calls per file, but not fewer of them: a file that grew is only found by asking.
  See the size above.
- **Entering btrfs subvolumes.** Needs the device number in every hard-link key and still counts shared blocks of snapshots
  once per snapshot.
- **Zero reclaimable bytes for protected data.** Reads like a measurement. An absent value cannot be added up by mistake.
- **A lock file per disk.** Makes the second process wait, or leaves a stale lock after a crash.

## Consequences

- A plan over an unchanged tree needs one query and no filesystem call. A scan needs one stat call per directory plus the
  share.
- Growth in place is visible late, up to the age in `files_measured_since`. A log that fills a disk is found by the free
  space alarm, not by this index.
- An ordinary user gets `partial` for trees with directories closed to it. Complete answers for `/` need root.
- A bind mount inside a scan is a mount point and is not entered, so its files count at their first place only.
- A file moved into a refreshed tree with links elsewhere is right in that tree at once, and above it after the next scan.

## Verification

`tools/disk-index/tests` compares the incremental index with one that starts empty and with `du`, also over 40 rounds of
random changes; that test found the double count of new hard links. It covers added, deleted, renamed and replaced directories, growth in place, hard links, sparse files,
closed directories, vanishing entries, links, mount points, names that are not UTF-8, budgets, a killed process, the claim,
protected data and a root whose disk is missing, replaced or lost during a scan. `bench/check_filesystems.py` does the
last part with real ext4 and btrfs filesystems in loop devices. Not covered here: a run on the build worker's disks, which is part of the integration.
