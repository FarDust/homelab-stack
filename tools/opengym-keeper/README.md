# opengym-keeper

First process of the openGym API container. It exists because openGym 1.4.7 keeps its data in files on one node. When openGym
supports PostgreSQL, remove it. Decision: [ADR](../../docs/adr/opengym_stack_adr.md). Operation: [runbook](../../docs/runbooks/opengym.md).

| Command | What it does |
| --- | --- |
| `run` | Checks the volume, starts openGym, copies its data to the restic store, makes the last copy after openGym exits |
| `health` | Succeeds when openGym answers at all |
| `init` | Prepares an empty volume for a new instance; refuses when the store has copies |
| `restore [--snapshot ID] [--only-final]` | Puts a verified copy on this volume as a new epoch; keeps the old files in `aside/` |
| `report` | Prints the newest copies as JSON |
| `accept` | Declares that a loss the keeper reported was intended |

Exit codes: 0 clean, 70 openGym ended by itself, 75 no good last copy, 76 the data moved to another node, 78 the volume or the settings were refused.

Settings are the `KEEPER_*` and `RESTIC_*` variables in `stacks/apps/opengym.yml`; openGym does not receive them. Metrics: port 9464, prefix
`opengym_keeper_`.

## Test

- `cargo test`, `cargo clippy --all-targets -- -D warnings`, `cargo fmt --check`.
- End to end, on a node with Docker, about 3 GB of memory for the containers: build the image, then
  `uv run e2e/run.py <keeper image> <opengym-web image>`. It uses invented people.
  It labels every container, volume and network it creates with the prefix and a random run id, and at the end removes only
  what has that label. When a name it needs is taken, it stops before it creates anything. Other resources whose names start
  with the prefix, also those of an earlier run or an older version of the test, are listed and stay. Downloaded images stay.
- The cleanup against a fake Docker, without a daemon: see [opengym-testkit](../opengym-testkit/README.md).
