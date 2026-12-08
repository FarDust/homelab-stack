# Changelog

## 0.1.1

- Refuse on swap only under 256 MiB free (was 1 GiB): the manager keeps cold pages in swap for days, which refused every helper container; active thrash is caught by memory PSI.
- The long-lived buildx builder (`^buildx_buildkit_`) is exempt and no longer spends the ad-hoc budget.
- Fix: read the container id from `Actor.ID`; Engine API 1.52 events have no top-level `id`, and 0.1.0 exited on the first start event.

## 0.1.0

- Follow container start events on the Swarm manager: refuse test-job names and starts over budget or under pressure, cap the rest (CPU shares 128, 1 CPU, 1 GiB, no swap), record every decision.
