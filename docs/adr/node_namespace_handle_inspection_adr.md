# Target-aware, read-only Linux handle inspection

## Context

The former `UnverifiedNamespace.complete()` stub left empty lsof results unknown
without collecting namespace evidence. A text-only path comparison also misses
open hardlinks and namespace-local aliases. The capacity investigation needs
useful reference evidence without converting it into permission to remove
unknown-custody files. This change is a separate observer, not a retention rule.

## Decision

Keep `HandleScanner` as the classification use case and inject an lsof runner
and a target-aware namespace port. `NamespaceInspector` combines typed target
and process ports with an injected monotonic clock. The CLI is the composition
root for Linux adapters; its inspection settings do not require destructive
retention settings. Domain models and mount/proc-stat parsers have no I/O.

1. Inventory the target's device/inode identities and metadata fingerprint,
   using its actual mount ID from an owned O_PATH descriptor and fdinfo.
   Reject symlink components and bounded inventory failures.
2. Use the existing psutil dependency to enumerate processes and threads. Record
   PID/TID, start ticks, task-directory inode, mount namespace and process-root
   identity/mount ID. Anchor later proc reads through owned task-directory fds.
3. Match cwd, process root, exe, FDs and file-backed maps by device/inode rather than path
   spelling. Preserve positive observations if another independent source fails.
   Recognize complete `-Fpcfn` lsof records even with an error exit or timeout;
   preserve them as typed evidence. Decode normal and timeout output with UTF-8
   surrogateescape so undecodable filename bytes do not discard earlier records.
   Threads in one thread group share VM, so one mapping table per PID is read;
   descriptor and filesystem views remain per-thread observations.
4. Read and recheck mountinfo for every observed `(namespace, root identity,
   root mount ID)` view, not only one representative per namespace. Match both
   target-subtree binds and ancestor binds that expose the target under another
   path, excluding its ordinary containing view.
5. Mark uncovered namespace pins incomplete. When an nsfs mount does not encode
   its namespace kind in mountinfo, anchor and verify the nsfs object before
   reopening that held object for `NS_GET_NSTYPE`. This queries metadata without
   setns, mounting, opening target contents or privilege changes. An unverified
   path/kind remains incomplete.
6. Re-inventory the target and census. Derive completeness from stable evidence,
   a nonempty process/thread/view census, no issues and a caller-supplied trusted
   expected PID namespace matching both observations. Missing trusted scope
   produces unknown; this tool does not discover or hardcode an initial PID
   namespace number.

The JSON scope is `procfs-visible-processes-and-per-root-mountinfo`. `complete`
describes observation coverage, not a negative result. Positive lsof or procfs
evidence yields `in_use`; a negative requires both successful empty lsof and
complete namespace evidence. Expected failures produce `unknown`, not `clear`.
Because pathname-based lsof can observe a substituted ancestor, its positive
result remains a conservative veto, not attribution. The CLI keeps the
`lsof_references` array empty and sets `lsof_details_withheld` on positives.
Only the descriptor-anchored namespace observer supplies detailed evidence.
The initial target inventory precedes lsof and the final inventory follows
procfs. Both observations share the stability check and the observation budget.
An unbracketed lsof can veto but cannot establish absence. This is not an
atomic snapshot and cannot exclude a transient swap restored between checks.

## Libraries and upstream contracts

psutil already owns process/thread enumeration; Pydantic owns evidence schemas,
pydantic-settings configuration and Typer/Rich the CLI. No new dependency is
introduced. Python's standard os/pathlib/mmap interfaces and util-linux fixtures
cover native file and namespace probes; no new privileged service is needed.

Kernel references consulted for the Linux ABI:

- [nsfs ioctl declarations](https://github.com/torvalds/linux/blob/v6.8/include/uapi/linux/nsfs.h)
  define NSIO 0xb7 and `NS_GET_NSTYPE` request 3.
- [namespace clone flags](https://github.com/torvalds/linux/blob/v6.8/include/uapi/linux/sched.h)
  identify mount and other namespace kinds.
- [fork implementation](https://github.com/torvalds/linux/blob/v6.8/kernel/fork.c)
  rejects CLONE_THREAD without CLONE_SIGHAND and CLONE_SIGHAND without CLONE_VM,
  supporting the one-mapping-table-per-thread-group optimization.
- [proc_pid_mountinfo](https://man7.org/linux/man-pages/man5/proc_pid_mountinfo.5.html)
  documents filesystem roots and process-root-relative mount points.

These references explain the selected ABI; native tests establish behavior on
the actual validation host, separately from reading upstream source.

## Alternatives

- Keep the stub: safe but offers no target-aware evidence for the investigation.
- Infer absence from empty lsof or namespace path strings: insufficient for the
  alias and partial-enumeration cases covered by regressions.
- Enter or mount every namespace: adds privilege and mutating operations outside
  this read-only observation requirement.
- Feed a scoped `clear` directly into deletion: conflates references with custody
  and atomic deletion safety, and is outside this change.

## Consequences and limits

No deletion policy, timer, service, capability, network exposure or host mount is
changed. The inspector does not make snapshots atomic: equal before/after
observations cannot rule out intermediate or future changes. Permission errors,
procfs hiding, churn and limits remain visible gaps. Arbitrary kernel-held or
in-flight references are outside the contract; an observed io_uring descriptor
explicitly reports its registered-file coverage as incomplete. A caller must
still establish custody and apply the existing retention safety rules.

The monotonic deadline is checked between observations; individual kernel I/O
calls are not interruptible by that check. A caller needing a wall-clock process
bound uses the existing native job supervisor, retaining timeout evidence.

## Verification and rollout

Focused tests cover empty/positive/partial evidence, target substitution and
change, PID/TID reuse, malformed mount data, ancestor binds, per-root views,
missing scope, elapsed budgets, lsof failure and CLI production wiring.
Native fixtures cover hardlink descriptors, mmap after fd closure, cwd, anchored
task identity rejection, nsfs metadata and namespace pins. Disposable util-linux
fixtures exercise an ancestor bind and an orphaned namespace pin when host
policy permits them. Skips are recorded explicitly rather than accepted as
executed coverage. Bounds and partial reads are tested through injected failures.

The orphan-pin fixture needs a filesystem with no pre-existing mount alias.
An alias of its parent can legitimately produce `IN_USE` before the unverified
pin would produce `UNKNOWN`. From `tools/node-retention` on Linux, use a fresh
tmpfs in a disposable user and mount namespace so only the fixture creates
aliases. The mount disappears when the namespace exits.

```sh
uv sync --frozen --python 3.13 --group dev
unshare --user --map-root-user --mount --propagation private sh -ec '
  mount -t tmpfs -o size=32m tmpfs /tmp
  export TMPDIR=/tmp
  .venv/bin/python -m pytest -v -rs tests/test_linux_namespace_scan.py \
    -k "ancestor_bind or orphan_namespace"
'
```

Keep the checkout and interpreter outside `/tmp` for this invocation. Require
two passes and no skips. If the host denies user mapping, use a compatible
worker rather than changing host policy or weakening the assertions.

Local tests and source review are separate from Linux validation, reviewed release,
installation and live acceptance. Deploy only the reviewed immutable release
through the existing node-retention install procedure; retain its predecessor
for rollback. Until those gates are recorded this implementation is source-only.
