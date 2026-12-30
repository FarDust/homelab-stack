# One list of data that the file cleaners leave in place

Status: accepted by the owner on 2026-12-29 (decision card 16ba97c4).

## Context

Three tools decide about old files on the nodes: `tools/node-retention`, the disk index and the job gate. Each was about to carry its own copy of
what may not go, in Python and in Rust, with entries that nobody had asked for. Copies drift, and a limit in code is not visible to the owner.

## Decision

- The list is configuration: `tools/shared/protected_data.json`. It is installed on each node as `/etc/homelab/protected-data.json`, and every
  file cleaner reads that one file at run time. No tool holds a copy.
- It has four groups, the ones the owner chose: AI models, the Jellyfin library, game saves and Minecraft worlds. A new group or entry needs the
  owner's answer first; a test compares the groups with this decision.
- A cleaner leaves such data where it is. An old copy is not removed; `node-retention kept` lists it as JSON (path, size, group, last use), and the
  owner decides on the page that shows it.
- `image_names` holds the tagged images that node-retention never removes, each with its reason. They were settings of one node before; here the
  owner can see them. They are not part of the four groups.
- A list that is missing or not valid is an error, and nothing is removed in that run.
- The system folders that node-retention refuses as deletion roots stay in its code. They were there before this decision.

## What a pattern may be

Lower case, at most one `*`, no other wildcard. Python, Rust and shell then match the same names. `not_when` names files that carry such a name and
are not such data, for example small `.onnx` files that a package installs again, or, by the hash of their
content, copies from a public library that each build unpacks again. A cleaner reads only small files that such an entry names.
`tools/shared/protected_data_cases.json` holds the cases that each
reader must pass.

Models are recognised by the names of model formats, plus two folders whose files have no telling name (`models--*` of the Hugging Face cache and
`.ollama/models`). `*.h5` (Keras) and `*.engine` (TensorRT) are in the list although other
data can use them: such a file only stays and is shown to the owner. General names such as `.bin` or `.pkl` are not in it, whatever the size.

## Limits

- A model under a general name is not recognised.
- A folder or cache that can only go as a whole stays when it holds one listed file. Where single files go, the others still go.
- Docker's own cleaners do not read the list, `image_names` included. node-retention looks at the file names that a stopped Swarm copy wrote before it removes the copy.

## Alternatives

- Constants in each tool with shared test cases: the tests find drift only after somebody changed one side.
- A size rule for unknown large files: it kept much that is not such data, and the owner had not asked for it.
- Extra folders for each node in the settings of one tool: the other tools would not know them.

## Rollout

Install the list on the node first, then the release that reads it, and compare a report-only run before and after.

### Moving another cleaner to the list

The job gate still has its own check. To switch it:

1. Install the list on the node and confirm that it is valid.
2. Read `/etc/homelab/protected-data.json` at the start of each cleaning run. When it is missing or not valid, remove nothing and fail.
3. Match names in lower case. In one `not_when` entry every given condition must hold. Hash only files that pass its size and name conditions, without
   changing their access time; a file that cannot be read counts as protected.
4. Pass every case of `protected_data_cases.json` in the cleaner's own tests.
5. Compare a report-only run of the old and the new check on each node, and explain every folder that only the old check keeps.
6. In the same release, remove the old name list, the size rule for unknown files and the separate list of exempt hashes.

## Verification

`tools/node-retention/tests/test_protected_data_list.py`, `test_protected_data_and_records.py` and `test_models_in_caches.py`.
