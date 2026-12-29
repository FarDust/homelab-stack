# ADR: Game servers keep a higher CPU weight than test containers

Date: 2026-12-29

## Context

The game server shares its node with CI. With the CPU saturated, the server logged tick stalls of up to 43 s. Gate jobs
in login sessions (`user.slice`, weight 20) and gate containers (low shares) already rank below it. A container started
with plain `docker run` had the same default weight as the server.

## Decision

A user systemd timer of the gate account runs `host-config/game-priority/game_priority.py` every minute. It sets 4096 CPU
shares on containers labelled as Pterodactyl server processes, through the Docker API, with no restart. It raises the
server's priority and caps nothing. Wings may reset the value when it re-creates or syncs a server; the timer restores it.

Install: copy the script to `~/.local/share/game-priority/`, the units to `~/.config/systemd/user/`, then
`systemctl --user enable --now game-priority.timer` (linger is on). Rollback: disable the timer and
`docker update --cpu-shares 0 <container>` (or restart the server at a planned time).

## Alternatives

- Lower every other container: they include services that are not tests.
- A CPU limit or pinning in the panel: caps the server.
- Root-owned cgroup settings: need a password at the node and are lost on container re-creation.

## Limits

I/O weight is not covered: the node's disks use `mq-deadline` with no I/O cost controller, so cgroup I/O weights have no
effect there. That needs a root change.

## Verification

`tests/test_game_priority.py`; on the node `cpu.weight` of the server scope is above 100 after the timer ran.
