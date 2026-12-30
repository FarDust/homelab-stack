# Compressed swap in memory (zram)

Host setting for the build worker. **Not approved and not applied**: it waits for the operator's decision. A Swarm deployment does not apply it.
Reason, cost and alternatives: [zram swap ADR](../../docs/adr/zram_swap_adr.md).

| File | Goes to |
| --- | --- |
| `zram-generator.conf` | `/etc/systemd/zram-generator.conf` |
| `memory-cap.conf` | `/etc/systemd/system/systemd-zram-setup@zram0.service.d/memory-cap.conf` |

No restart of the node, Docker or any service is needed.

## Before

1. The CI admission gate runs with `LANES_MIN_SWAP_FREE_KB=9437184` (3 GB plus the 6 GB added here), so the new room admits no extra jobs.
2. The node is calm: `/proc/pressure/memory` shows `full avg60=0.00` and `MemAvailable` is above 6 GB.
3. Record `swapon --show`, `free -m` and `grep -r . /sys/module/zswap/parameters/`.

## Apply

`NEEDRESTART_MODE=l` keeps the package installation from restarting other services.
The package brings its own `/etc/systemd/zram-generator.conf`; `--force-confold` keeps the one installed here.

```sh
sudo install -D -m 0644 zram-generator.conf /etc/systemd/zram-generator.conf
sudo install -D -m 0644 memory-cap.conf /etc/systemd/system/systemd-zram-setup@zram0.service.d/memory-cap.conf
sudo env NEEDRESTART_MODE=l apt-get install --no-install-recommends -o Dpkg::Options::=--force-confold systemd-zram-generator
sudo systemctl daemon-reload
echo N | sudo tee /sys/module/zswap/parameters/enabled   # pages would be compressed twice otherwise
sudo systemctl start dev-zram0.swap
```

## Check

- `swapon --show` lists `/dev/zram0`, 6 GB, priority 100, above the disk swap.
- `cat /sys/block/zram0/mm_stat`: the fourth column, the memory limit, is 3221225472.
- After 24 hours, compare minutes with `node_pressure_memory_stalled_seconds_total` at 8 % or more, `node_vmstat_pswpout` and free memory with the figures in the ADR.

## Way back

`swapoff` moves up to 6 GB back into memory or the disk swap. Run it only while `MemAvailable` plus free disk swap is well above the used part of `/dev/zram0`.

```sh
sudo swapoff /dev/zram0
echo Y | sudo tee /sys/module/zswap/parameters/enabled
sudo rm /etc/systemd/zram-generator.conf /etc/systemd/system/systemd-zram-setup@zram0.service.d/memory-cap.conf
sudo systemctl daemon-reload
```

Then restore the previous value of the gate.
