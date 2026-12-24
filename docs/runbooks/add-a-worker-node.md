# Add a worker node to the Swarm

Verified on 2026-12-24 with a WSL node. Host names, addresses and measurements of each node stay in the private records.

Run the steps in order and stop at the first one that fails. A join does not move existing services while `ephemeral-rebalance` runs with `REBALANCE_APPLY=false`, but global services start on the new node at once.

## 1. Prepare the host

- On a machine that already has Docker, run `docker info` first. An old Swarm membership has to be left before the join.
- Install Docker CE and Tailscale from their official repositories. Hold the Docker packages so that an automatic update does not restart the daemon.
- On a personal machine, tell its owner that global services also act on the host: `inotify-sysctl-reconciler` writes in `/etc/sysctl.d`, and `disk-cleanup` prunes containers and build cache.
- Join the tailnet with the cluster tag. The tag needs an owner in the tailnet policy. Use the login link; do not put an auth key in a command.
- Set `"mtu": 1280` in `/etc/docker/daemon.json` and `net.ipv4.tcp_mtu_probing=1` ([why](../troubleshoot/wsl-tailscale-mtu-black-hole.md)).
- Make Docker start after the tailnet address exists: a `docker.service` drop-in with `After=tailscaled.service` and a bounded wait for `tailscale0`.
- Create the folder that node-exporter reads. Without it, node-exporter logs an error on every scrape:

  ```sh
  sudo install -d -m 0755 /var/lib/node_exporter/textfile_collector
  ```

- Restart the host once and check that Tailscale and Docker return with nobody signed in.

On WSL, also:

- Keep the distro running with a Windows scheduled task that starts at boot.
- Set `generateResolvConf=false` in `/etc/wsl.conf` and link `/etc/resolv.conf` to the systemd-resolved stub, so that Tailscale can manage DNS.
- Turn off `automount` and `interop`. cadvisor and node-exporter mount `/`, so a mounted Windows drive would be visible to them. This is not a full barrier, because root in the distro can still mount a drive. Do not join a PC whose files must stay out of reach of the cluster.

## 2. Check the network

From the new node, test every node that is already in the Swarm:

| Port | Needed to |
| --- | --- |
| 2377/tcp | the manager |
| 7946/tcp and 7946/udp | every node |
| 4789/udp | every node |

A node that carries only the cluster tag cannot reach a Swarm node without that tag unless the tailnet policy grants it.

Run `tailscale ping <node>` too. `via DERP` means that the traffic is relayed and the overlay will be slow. Place bandwidth-heavy services elsewhere.

Test packet loss with UDP as well as with ping, over Wi-Fi in particular. Lost UDP packets show up in the Docker log as `UDP probes failed`.

## 3. Install the rclone volume plugin

Do this before the join, so that a service with an rclone volume can start there.

1. Create the folders:

   ```sh
   sudo install -d -m 0755 /var/lib/docker-plugins/rclone/config /var/lib/docker-plugins/rclone/cache
   ```

2. Copy `gcs-creds.json` and `rclone.conf` from an existing worker as one stream between two SSH connections. Nothing is written on the machine in between. Do not print the files.

   ```sh
   ssh <existing-worker> 'sudo tar -C /var/lib/docker-plugins/rclone/config --numeric-owner -cf - gcs-creds.json rclone.conf' \
     | ssh <new-node> 'sudo tar -C /var/lib/docker-plugins/rclone/config --numeric-owner -xpf -'
   ```

   Compare owner, mode and a SHA-256 on both sides. This credential opens the storage bucket, so give a node that is easy to reach or not encrypted a narrower credential.

3. Install the same plugin version as the other workers and give it cache limits that fit the disk. The values below are for a node with plenty of free disk; use a smaller cache on a small or slow disk.

   ```sh
   sudo docker plugin install rclone/docker-volume-rclone:amd64-1.75.2 --alias rclone --grant-all-permissions \
     args="--vfs-cache-max-size=4G --vfs-cache-min-free-space=20G"
   ```

`rclone-fixer` skips nodes with `node.ephemeral=true`, so nothing repairs the plugin there. See [rclone troubleshooting](../troubleshoot/rclone.md).

## 4. Join and label

- Save the output of `docker service ls` and the running tasks per node, to compare afterwards.
- Join as a worker with the tailnet address as the advertise address and the data path address.
- Keep the join token out of arguments, output and logs. Send it over SSH standard input to a process that calls `POST /swarm/join` on the Docker socket.
- Add the labels at once, only from [Node labels](../node-labels.md). A laptop or a WSL node gets `node.ephemeral=true`.

## 5. Verify

- `docker node ls` shows the node as Ready and Active.
- No service is short of replicas, and the tasks on the older nodes are the same as before.
- Every global service whose constraints match the node runs there.
- Prometheus has a `node_uname_info` series for the node.
- A temporary service pinned to the node with `node.hostname` reaches a service on another node over an overlay network.
- A temporary service on the node lists an rclone volume that is mounted read-only.
- Remove the temporary services, network and volume.

## Undo

Stop and ask before draining or removing a node; `AGENTS.md` does not allow agents to drain one.
