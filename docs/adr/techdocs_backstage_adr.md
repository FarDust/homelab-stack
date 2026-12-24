# TechDocs and Backstage catalog files

- Status: accepted
- Date: 2026-12-23
- Implementation: `catalog-info.yaml`, `mkdocs.yml`, `docs/index.md`, `tests/test_docs_site.py`, the "Test the documentation site" step in `.github/workflows/pre-commit.yml`

## Context

The repository had about 120 documents and no catalog entity or TechDocs configuration, so a Backstage instance could neither register it nor publish its decisions. Nine links left `docs/` through relative paths, which work on GitHub and break in a published site. Twenty-six decision records were not in the index.

## Decision

1. `docs/README.md` becomes `docs/index.md`, the TechDocs entry point. MkDocs refuses to choose between the two names, so only one exists; GitHub shows it through the link in `AGENTS.md`.
2. `mkdocs.yml` uses the `techdocs-core` plugin and no `nav`. MkDocs derives the navigation from the tree, so every ADR is published without a second list that can go stale. The topic index stays in `docs/index.md`.
3. Links inside `docs/` stay relative. Links to files outside `docs/` (tools, tests, host configuration) use the GitHub URL of the main branch.
4. `catalog-info.yaml` declares one `Component` owned by `user:FarDust`, as in the owner's other repositories, with `backstage.io/techdocs-ref: dir:.`.
5. A test without MkDocs guards the rules on every change: relative links resolve and stay inside `docs/`, every ADR is in the index, and the catalog entity has the fields TechDocs needs. CI also runs `mkdocs build --strict`.

## Alternatives

- An explicit `nav` with every ADR: a second index of about 90 lines; rejected because the test already forces each ADR into `docs/index.md`.
- Keeping `docs/README.md` and generating `index.md` at build time: Backstage builds straight from the repository, so the generated file would be missing there.
- One entity per stack: useful once services are modelled in a catalog; not needed to publish these documents.

## Consequences

- Links and bookmarks to `docs/README.md` stop working on `main`; references in the repository were updated.
- A new ADR fails the test until it is listed in the index.
- Registration in a Backstage instance and publication are separate steps and are not part of this change.

## Libraries

| Library | Role | Stars / provider | Licence |
| --- | --- | --- | --- |
| MkDocs | static site build | over 20,000 stars | BSD-2-Clause |
| `mkdocs-techdocs-core` | the plugin set Backstage uses | first-party Backstage project (CNCF) | Apache-2.0 |

## Verification

- `uv run --no-project --with pytest --with pyyaml pytest -q tests/test_docs_site.py`
- `uv run --no-project --with mkdocs-techdocs-core==2.0.0 mkdocs build --strict --site-dir <temporary directory>`
