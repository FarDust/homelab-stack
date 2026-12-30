# openGym: create, check, move, recover

Decision and limits: [ADR](../adr/opengym_stack_adr.md). Run everything from the repository root on the Swarm manager, in bash, with the
variables loaded (`set -a; . ./.env; set +a`). No step prints a secret. `gym` below stands for:

```bash
gym() { uv run --project tools/opengym-ops opengym-ops "$@"; }
```

## Bring the merged files to the manager

`cluster-utils` deploys only files that are byte-identical to `origin/main`, and the shared checkout can be behind it or hold other people's
changes. Do not pull, reset or stash there. Take over only the files that a deploy needs, and only when nothing unpublished is lost:

```bash
take() {  # take <path>...: a local version that was never published stays, and is reported
  local listed file
  git fetch -q origin main && listed=$(git ls-tree -r --name-only origin/main -- "$@") && [ -n "$listed" ] || { echo "NOT TAKEN: $*"; return 1; }
  while IFS= read -r file; do
    if [ -e "$file" ] && [ -z "$(git log origin/main -m -1 --format=%h --find-object="$(git hash-object --no-filters "$file")" -- "$file")" ]; then
      echo "KEPT, not published: $file"
    else
      git restore --source=origin/main --worktree -- "$file"
      git ls-files --error-unmatch -- "$file" >/dev/null 2>&1 || git add --intent-to-add -- "$file"  # the check wants tracked files
    fi
  done <<< "$listed"
}
take stacks/apps/opengym.yml tools/opengym-ops
```

For a file that was kept, ask its owner to publish it first. Never use `--allow-unreviewed-source` to get past it.

## Create the instance

Stop at the first step that fails.

1. **Image.** Build it on the build node, never on the manager, push it to the private registry and set `OPENGYM_API_IMAGE` to the name with its
   digest (`name:tag@sha256:...`); `gym init` and `gym move` refuse an image without one. Build from the separate private checkout.
2. **Variables.** Fill in the `OPENGYM_*` entries that `.env.example` describes. Leave `OPENGYM_ROUTE_ENABLED=false`.
3. **Keycloak.** The first command also writes the client secret to `secrets/opengym/`.

   ```bash
   H=opengym.${LOCAL_DOMAIN}
   uv run cluster-utils keycloak upsert-oidc-client --realm sigilcore --client-id opengym --service opengym --name openGym \
     --root-url "https://$H" --redirect-uri "https://$H/api/oidc/callback" --web-origin "https://$H" \
     --valid-post-logout-redirect-uri "https://$H/"
   uv run cluster-utils keycloak upsert-group-mapper --realm sigilcore --client-id opengym
   uv run cluster-utils keycloak grant-user-group --help   # add the owner to opengym and opengym-admin
   ```

   Then check in the admin console: standard flow only, no wildcard redirect. Set *PKCE method* to S256; `cluster-utils` has no option for it.
4. **Other secrets.** Existing files stay as they are.

   ```bash
   umask 077; cd secrets/opengym
   new() { [ -s "$1" ] || openssl rand -hex "$2" | tr -d '\n' > "$1"; }
   new s3_access_key 10; new s3_secret_key 20; new restic_password 32; cd -
   ```

   Save `restic_password` in the operator's password store **now**. Without it every copy is unreadable.
5. **Bucket:** `gym bootstrap-bucket` must print `PROVED ... snapshot_delete=refused`.
6. **Volume:** `gym init`. It refuses when the store already holds copies.
7. **Deploy openGym:** `uv run cluster-utils deploy stack apps-opengym --timeout 420`.

   **Load the scrape job and the alerts** by deploying Prometheus alone:

   ```bash
   take stacks/main/traefik.yml stacks/main/configs/prometheus stacks/main/configs/grafana
   uv run cluster-utils deploy service prometheus --bump-config
   ```

   > **Do not deploy the stack `main-traefik`.** Its configs and secrets have `CONFIG_VERSION` in their names, so a full deploy also replaces
   > Traefik, which serves every private app, and Portainer and Grafana. The command above changes only Prometheus. The Grafana files are
   > taken over because the source check covers every file the stack names; Grafana itself is not deployed.

   Check that `docker service ps main-traefik_traefik` shows the same task as before, and that Prometheus has the target `opengym`.
8. **Drill before real data:** check the free space of the Docker disk on the target, then `gym move --to <other tier>` and back. Write both times in the ADR.
9. **Route:** set `OPENGYM_ROUTE_ENABLED=true` and deploy again.
10. **Probe:** in a pull request, remove `opengym` from `disabled` in `stacks/main/configs/gatus/probes.yml` and run `scripts/gatus_probes.py generate`.
    After the merge, deploy Gatus alone, not the stack `main-uptime`:

    ```bash
    take stacks/main/uptime.yml stacks/main/configs/gatus
    uv run cluster-utils deploy service gatus --bump-config
    ```

## Check

- `gym status`: `newest_verified` is less than 10 minutes old.
- In a browser on the tailnet: sign in, log a workout, reload, sign out. A Keycloak user outside the group must be refused.
- From outside the tailnet the name must not answer.

## Move to another node

`gym move --to <load.tier of the target>`. It prints the time of each step. Before it stops openGym it checks that `cluster-utils` will accept
the deploy: the stack file is the reviewed one and GitHub answers. A failure before the target owns the data starts the old node again.
After that point, going back is another move. If only the deploy fails, the data are already on the target: remove the cause and run
`uv run cluster-utils deploy stack apps-opengym --timeout 420`; do not move again.

If RustFS runs on the target node too, the live data and the copies share one machine until you move back.

If the old node is down, **first switch it off or confirm that it is off**. Swarm also reports a node as down when only the network is cut, and openGym then
keeps running there. Two running copies would each accept workouts, and one set would be lost. Then run `gym move --to <tier> --source-is-off <old node>`. It uses the
newest good copy and prints its age. When the old node returns, Swarm does not start openGym there, and the keeper refuses its older epoch as long as it can
read the store. Keep that volume until someone has checked it for newer workouts.

## Alerts

| Alert | Do this |
| --- | --- |
| `OpenGymCopyLate` | Read the API log. If RustFS is down, repair it; copies continue by themselves. |
| `OpenGymMetricsMissing` | Read the API log for `REFUSED`. Never run `init` over a volume that had data. |
| `OpenGymDataDamaged` | Restore, see below. |
| `OpenGymDataSuspect` | A profile, or many of its workouts, disappeared; the log names the file. Was that intended, for example a deleted profile or "reset everything"? Then run `opengym-keeper accept` in the container. It takes effect with the next copy, within 10 minutes, also when openGym writes other data before that. It covers only the reported losses: a further one is reported again. Otherwise restore. |
| `OpenGymDataNotWritable` | Check free space and the mount on the node. A restart does not help. |
| `OpenGymRestoreCheckFailed`, `OpenGymRestoreCheckOld` | Read the log. Do not move or upgrade until a check passes. |
| `OpenGymSnapshotsMany` | Run `restic forget --prune` with the RustFS root key, from a one-off job. The keeper's key cannot. |

## Recover

- **Damaged or lost data on a healthy node:** `gym restore`, or `gym restore --snapshot <id>` for an older good copy. It stops openGym, restores
  the newest good copy, compares every hash, raises the epoch and deploys. The replaced files stay in `/state/aside`. If the restore fails,
  openGym starts again with the data it had. `move` refuses here, because it needs a good last copy.
- **RustFS lost:** restore its volume from the off-host backup first. Those copies can be 24 hours old, and the live volume is newer: do not
  overwrite it.

## Roll back and upgrade

- **Upgrade:** match the private API build to the pinned `web` version, run the private integration tests, build and deploy.
- **Roll back the API:** only together with a restore of a copy made before the upgrade.
- **Take it offline:** set and export `OPENGYM_ROUTE_ENABLED=false`, run `uv run cluster-utils deploy stack apps-opengym --timeout 420` and verify the web service label `traefik.enable=false`. Alternatively scale both services to 0. The volume and the copies stay.
- **Failed in-place restore:** keep the API stopped until the restore task has ended and the volume and epoch have been verified.
