# Docker data filesystem

Reviewed host setting for the storage node's ext4 volume at `/var/lib/docker`. A Swarm deployment does not apply it.
The value lives in the filesystem itself, so it survives a reboot and is lost only when the filesystem is made again.

| Setting | Value | ext4 default |
| --- | --- | --- |
| Blocks reserved for root | 1 percent | 5 percent |

After creating the filesystem, or to restore the setting (online, no restart):

```sh
device=$(findmnt -no SOURCE /var/lib/docker | head -1)
sudo dumpe2fs -h "$device" | grep -E 'Filesystem state|Reserved block count'  # expect: clean
sudo tune2fs -m 1 "$device"
```

Rollback: `sudo tune2fs -m 5 "$device"`.

Reason and alternatives: [node root filesystem alerts ADR](../../docs/adr/node_root_filesystem_alerts_adr.md), "Root reserve of the Docker data disk".
