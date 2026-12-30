# Changelog

## 0.1.0

- First version: volume guard, verified copies to restic, last copy after the stop, restore, daily restore check, metrics.
- The end-to-end test labels each container, volume and network it creates and removes only those. It stops before it creates
  anything when a name it needs is taken, and reports what it could not remove.
