# opengym-testkit

Used by `tools/opengym-ops/drill` and external integration tests. Every container, volume and network of a run gets a label with
the prefix and a random run id. A run stops before it creates anything when a name it needs is taken, and its cleanup removes
only what has its label.

Tests of both users with a fake Docker, without a daemon, from the repository root:

```bash
uv run --no-project --with ./tools/opengym-testkit --with typer==0.21.1 python -m unittest discover -s tools/opengym-ops/drill
```
