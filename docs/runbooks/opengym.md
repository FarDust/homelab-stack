# openGym: create, check, move, recover

Decision and limits: [ADR](../adr/opengym_stack_adr.md). Run everything from the repository root on the Swarm manager, in bash, with the
variables loaded (`set -a; . ./.env; set +a`). No step prints a secret. `gym` below stands for:

```bash
gym() { uv run --project tools/opengym-ops opengym-ops "$@"; }
```

## Create the instance

Stop at the first step that fails.

1. **Image.** Build it on the build node, never on the manager, push it to the private registry and set `OPENGYM_API_IMAGE` to the name with its
   digest: `docker build -t <registry>/opengym-api-keeper:1.4.7-k0.1.0 tools/opengym-keeper`.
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
7. **Deploy:** `uv run cluster-utils deploy stack apps-opengym`, then load the
   scrape job and the alerts: raise `CONFIG_VERSION` and deploy `main-traefik`, whose stack holds the Prometheus configuration.
8. **Drill before real data:** `gym move --to <other tier>` and back. Write both times in the ADR.
9. **Route:** set `OPENGYM_ROUTE_ENABLED=true` and deploy again.
10. **Probe:** in a pull request, remove `opengym` from `disabled` in `stacks/main/configs/gatus/probes.yml` and run `scripts/gatus_probes.py generate`.
    After the merge, deploy `main-uptime`.

## Check

- `gym status`: `newest_verified` is less than 10 minutes old.
- In a browser on the tailnet: sign in, log a workout, reload, sign out. A Keycloak user outside the group must be refused.
- From outside the tailnet the name must not answer.

## Move to another node

`gym move --to <load.tier of the target>`. It prints the time of each step. A failure before the target owns the data starts the old node
again. After that point, going back is another move.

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
| `OpenGymDataSuspect` | Was the loss intended, for example a deleted profile? Run `opengym-keeper accept` in the container. It accepts only the state that was reported; after another change, wait for the new report. Otherwise restore. |
| `OpenGymDataNotWritable` | Check free space and the mount on the node. A restart does not help. |
| `OpenGymRestoreCheckFailed`, `OpenGymRestoreCheckOld` | Read the log. Do not move or upgrade until a check passes. |
| `OpenGymSnapshotsMany` | Run `restic forget --prune` with the RustFS root key, from a one-off job. The keeper's key cannot. |

## Recover

- **Damaged data on a healthy node:** restore in place. `move` refuses here, because it needs a good last copy. Scale the API to 0, raise `OPENGYM_EPOCH` by
  one, run the image's `restore` command as a one-off job with the service's volume, network and secrets (`restore --snapshot <id>` for a certain copy;
  the default is the newest good one), and deploy. Damaged files stay in `/state/aside`.
- **RustFS lost:** restore its volume from the off-host backup first. Those copies can be 24 hours old, and the live volume is newer: do not
  overwrite it.

## Roll back and upgrade

- **Upgrade:** change the version in `tools/opengym-keeper/Dockerfile` and in the `web` image together, run
  `tools/opengym-keeper/e2e/run.py`, build, deploy.
- **Roll back the API:** only together with a restore of a copy made before the upgrade.
- **Take it offline:** `OPENGYM_ROUTE_ENABLED=false`, or scale both services to 0. The volume and the copies stay.
