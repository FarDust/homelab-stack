# disk-index

One bounded scan of a filesystem and a persistent index, so that cleaners stop reading whole trees from a slow disk.
A scan compares each known directory by one stat call and reads only those that changed. Decision record, with what an
unchanged directory proves and what it does not: [docs/adr/disk_index_adr.md](../../docs/adr/disk_index_adr.md).

```bash
disk-index scan --root /tmp                       # first run: everything; later runs: what changed, plus a 5 % share
disk-index query --path /tmp/job-1 --json         # from the index, no filesystem call
disk-index query --path /tmp --depth 1 --min-bytes 1000000000 --large-files 20 --json
disk-index refresh --path /tmp/job-1 --json       # measures every file of one tree again
disk-index export --json                          # one summary per root, for a database
disk-index docker-sizes put < sizes.json          # sizes that the caller took from the Docker API
```

The index is `/var/lib/disk-index/index.sqlite` unless `--db` or `DISK_INDEX_DB` says otherwise. Use one file per host.
It is a cache: delete it and the next scan builds it again.

## Before a deletion

The index finds candidates. It does not authorize a deletion: run `refresh` on the candidate, or measure it yourself,
right before. A `query` answer can miss growth of an existing file; `staleness` says since when.

Every tree and every large file has a `protection`:

- `protected`: it is, holds or belongs to a system tree, Docker data, the media library, a model folder, model weights, a
  game world or a save. `rule` and `path` say what decides it.
- `none_found`: everything was read and no rule applies. This does not say that it can go. Only these trees have
  `reclaimable_bytes`.
- `unknown`: part of it was not read. Never a candidate.

The rules are those of `node-retention`, and both tools are tested with `tools/shared/protection_cases.json`. They know
nothing of a caller's own settings, so a caller with more protected paths applies those itself.

## Exit codes

| Code | `status` | Meaning |
|---|---|---|
| 0 | `complete` | nothing is missing and nothing is older than `--max-age` and `--max-file-age` |
| 1 | `error` | no answer; `code` and `message` say why |
| 2 | | wrong command line, no JSON |
| 10 | `partial` | part of the tree was not read: budget, permission, another filesystem, or found but not listed yet |
| 11 | `stale` | nothing is missing, but the answer is older than the caller accepts, or the disk of the root is not there |
| 12 | `already_running` | another process scans the same disk; nothing was read, the existing index stays in use |

With `--json` the answer is one document of [schema/disk-index.v1.schema.json](schema/disk-index.v1.schema.json).
Within version 1 a field can be added; none is removed or gets another meaning. A path has `text` (absent when it is not
UTF-8) and `base64` (always). `--path-base64` takes the second form.

## Staleness

Every tree in an answer carries `staleness`:

- `structure_as_of`: every name added, removed or renamed before this time is in the index.
- `files_measured_since`: no file of the tree was measured before this time. A file that was written or read in place
  after it can have another size or time now.
- `kind`: `since_last_scan`, `file_facts_older_than_structure`, `unknown` (something was never listed) or
  `root_unavailable` (see below).

## Filesystems

A scan stays on the filesystem of its root. Mounts below it are counted in `mount_points`. Another filesystem that no
mount names, such as a btrfs subvolume or snapshot, makes the answer `partial`, and `skipped_filesystems` lists it. Scan
it as a root of its own to index it.

The index records on which filesystem each root lies: type, UUID or source, mount point and mounted tree. When the disk
is not mounted, or another one is in its place, a scan or refresh changes nothing and ends with 1 and the code
`filesystem_changed` (`not_a_directory` when the path is gone too). The known figures stay, with the status `stale` and
`unavailable_since`. They are current again after the next scan that finds the disk. When the change is intended, `disk-index scan --root PATH
--accept-new-filesystem` drops what is known about the root and starts again. The first scan of a root has nothing to
compare with, so run it with the disk mounted.

## Limits of a run

`--max-seconds` (600), `--max-iops` (1000 filesystem calls per second) and `--max-calls` bound a run, and the process
puts itself into the idle I/O class and at nice 19. The idle class works only with an I/O scheduler that has classes
(`bfq`, `mq-deadline`); `--max-iops` works everywhere. A run that hits a limit ends with 10, and the next one goes on
from there. A directory that needs more calls than a run has left is put off until all others are read. One that needs
more than a whole run allows stays unread and keeps the scan `partial`: raise the limit for it.

A timer with one scan per root:

```ini
[Service]
Type=oneshot
StateDirectory=disk-index
StateDirectoryMode=0750
ExecStart=/usr/local/bin/disk-index scan --root /tmp --json
SuccessExitStatus=10 12
```

Run as root to see every directory. An ordinary user gets `partial` for trees with directories closed to it. The index
names every file of 64 MiB or more and every directory, so it is not readable for other users.

## Reading the index with SQL

Open the file read-only. The tables are private; these views are the interface. Times are Unix seconds unless the name
ends in `_ns`; names and paths are blobs.

| View | One row per |
|---|---|
| `v_root` | indexed root: `path`, `device`, `structure_as_of`, `pass_open`, `directory_id`, filesystem, `unavailable_since` |
| `v_directory` | directory: identity, owner, own and subtree sums, `complete`, `protection`, `protected_by`, `measured_at`, `files_measured_since`, `root_unavailable_since` |
| `v_directory_path` | directory: full `path` (walks the tree, so filter on `root_id`) |
| `v_large_file` | file with 64 MiB or more allocated |
| `v_docker_size` | image, container or volume size that a caller stored |
| `v_scan` | scan or refresh, with its counters as JSON in `report` |

The subtree sums of a directory change together at the end of a scan. A `refresh` updates the sums of the refreshed tree
only; the directories above it follow with the next scan. Protected data that a refresh finds counts for them at once.

## Docker sizes

`docker-sizes put` replaces all stored sizes with one document:

```json
{"observed_at": 1798000000, "sizes": [{"object": "image", "id": "sha256:...", "size_bytes": 1, "shared_bytes": 0}]}
```

`object` is `image`, `container` or `volume`; `shared_bytes` can be left out.

## Development

`cargo test` needs Linux and an ordinary user. On another system `cargo check` still covers the whole crate; without a C
compiler for the target, set `SQLITE3_LIB_DIR` to any directory and add
`--no-default-features --target x86_64-unknown-linux-musl`. CI
(`.github/workflows/check-disk-index.yml`) runs the tests, validates real answers against the schema, counts system calls
with `strace`, scans real ext4 and btrfs filesystems and attaches the static binary with its SHA-256.
