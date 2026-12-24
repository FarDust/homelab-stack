# Add a worker node to the Swarm

Verified on 2026-12-24 with a WSL node. Host names, addresses and measurements of each node stay in the private records.

Run the steps in order and stop at the first one that fails. A join does not move existing services while `ephemeral-rebalance` runs with `REBALANCE_APPLY=false` (the default; check the running service), but global services start on the new node at once.

## 1. Prepare the host

- On a machine that already has Docker, run `docker info` first. If it still belongs to a Swarm, ask the operator to take it out before the join.
- Install Docker CE and Tailscale from their official repositories. Hold the Docker packages so that an automatic update does not restart the daemon.
- On a personal machine, tell its owner that global services also act on the host: `inotify-sysctl-reconciler` writes in `/etc/sysctl.d`, and `disk-cleanup` prunes containers and build cache.
- Join the tailnet with the cluster tag. The tag needs an owner in the tailnet policy. Use the login link that `sudo tailscale up --advertise-tags=tag:<cluster-tag>` prints; do not put an auth key in a command.
- Make Docker start after the tailnet address exists. Save this as `/etc/systemd/system/docker.service.d/10-after-tailnet.conf` and run `sudo systemctl daemon-reload`:

  ```ini
  [Unit]
  After=tailscaled.service
  Wants=tailscaled.service

  [Service]
  # Swarm needs the tailnet address. Start anyway after 60 seconds.
  ExecStartPre=-/bin/sh -c 'for i in $(seq 1 60); do ip -4 addr show tailscale0 2>/dev/null | grep -q "inet 100\\." && exit 0; sleep 1; done; exit 1'
  ```

- Create the folder that node-exporter reads. Without it, node-exporter logs an error on every scrape:

  ```sh
  sudo install -d -m 0755 /var/lib/node_exporter/textfile_collector
  ```

- Restart the machine once, with its owner's consent, and check that Tailscale and Docker return with nobody signed in.

On WSL, also:

- Set `net.ipv4.tcp_mtu_probing=1` ([why](../troubleshoot/wsl-tailscale-mtu-black-hole.md)). `"mtu": 1280` in `/etc/docker/daemon.json` does the same job for containers on the default bridge only; overlay networks take the MTU from their own options.
- Keep the distro running with a Windows scheduled task that starts at boot and runs `wsl.exe -d <distro> -u root --exec /bin/sleep infinity`.
- Set `generateResolvConf=false` in `/etc/wsl.conf` and link `/etc/resolv.conf` to the systemd-resolved stub, so that Tailscale can manage DNS.
- Set `enabled=false` under `[automount]` and under `[interop]` in `/etc/wsl.conf`. cadvisor and node-exporter mount `/`, so a mounted Windows drive would be visible to them. This is not a full barrier, because root in the distro can still mount a drive. Do not join a PC whose files must stay out of reach of the cluster.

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

2. Copy `gcs-creds.json` and `rclone.conf` from an existing worker as one stream between two SSH connections. Nothing is written to disk on the machine in between. Both accounts need `sudo` without a password prompt. Do not print the files.

   ```sh
   ssh <existing-worker> 'sudo tar -C /var/lib/docker-plugins/rclone/config --numeric-owner -cf - gcs-creds.json rclone.conf' \
     | ssh <new-node> 'sudo tar -C /var/lib/docker-plugins/rclone/config --numeric-owner -xpf -'
   ```

   Compare owner, mode and a SHA-256 on both sides. This credential opens the whole storage bucket. Give a node that is easy to reach or not encrypted its own account with a grant on one managed folder, and let the node create its own key. Then test a mount inside that folder (write, read, delete) and one outside it, which has to fail.

3. Install the same plugin version as the other workers and give it cache limits that fit the disk. The values below are for a node with plenty of free disk; use a smaller cache on a small or slow disk.

   ```sh
   sudo docker plugin install rclone/docker-volume-rclone:amd64-1.75.2 --alias rclone --grant-all-permissions \
     args="--vfs-cache-max-size=4G --vfs-cache-min-free-space=20G"
   ```

`rclone-fixer` skips nodes with `node.ephemeral=true`, so nothing repairs the plugin there. See [rclone troubleshooting](../troubleshoot/rclone.md).

## 4. Join and label

- Save the output of `docker service ls` and the running tasks per node, to compare afterwards.
- Join as a worker, with the tailnet address of the node as listen, advertise and data path address. Keep the token out of arguments, output and logs. Save this as `join.py` on the new node:

  ```python
  import http.client, json, socket, sys

  token = sys.stdin.read().strip()
  if not token:
      sys.exit("no token on standard input")
  node, manager = sys.argv[1:3]
  body = {"ListenAddr": f"{node}:2377", "AdvertiseAddr": node, "DataPathAddr": node,
          "RemoteAddrs": [f"{manager}:2377"], "JoinToken": token}
  conn = http.client.HTTPConnection("docker")
  conn.sock = socket.socket(socket.AF_UNIX)
  conn.sock.connect("/var/run/docker.sock")
  conn.request("POST", "/swarm/join", json.dumps(body), {"Content-Type": "application/json"})
  answer = conn.getresponse()
  print("HTTP", answer.status)
  if answer.status != 200:
      sys.exit(answer.read().decode().replace(token, "<token>"))
  ```

  Then send the token from the manager straight into it. `HTTP 200` means joined. After any other answer, check `docker info`, fix the cause and try again:

  ```sh
  ssh <manager> 'docker swarm join-token -q worker' | ssh <new-node> 'sudo python3 join.py <node-tailnet-ip> <manager-tailnet-ip>'
  ```

- Add the labels at once, because services can be placed on the node as soon as it has joined. Use labels only from [Node labels](../node-labels.md). A laptop or a WSL node gets `node.ephemeral=true`. On the manager:

  ```sh
  docker node update --label-add node.ephemeral=true --label-add load.tier=light <node>
  ```

## 5. Verify

- `docker node ls` shows the node as Ready and Active.
- No service is short of replicas, and the tasks on the older nodes are the same as before.
- Every global service whose constraints match the node runs there.
- Prometheus has a `node_uname_info` series for the node.
- A temporary service pinned to the node with `node.hostname` reaches a service on another node over an overlay network.
- A temporary service on the node lists an rclone volume that is mounted read-only.
- Remove the temporary services, network and volume.

## Undo

Stop and ask the operator before you drain a node, run `docker swarm leave` on it or remove it. This also holds for a join that failed the checks above: global services already run there. `AGENTS.md` does not allow agents to drain a node.
