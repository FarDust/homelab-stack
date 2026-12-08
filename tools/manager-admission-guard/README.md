# Manager admission guard

Runs on the Swarm manager. For every container that starts without a Swarm task label (an ad-hoc `docker run`):

- refuses (stops) it when its name matches a test-job pattern, when more than `max_adhoc` ad-hoc containers run, or when memory PSI, swap headroom or CPU PSI are past their thresholds;
- otherwise caps it at CPU shares 128, 1 CPU and 1 GiB with no swap, never loosening a limit the job set itself;
- leaves alone Swarm tasks, the long-lived buildx builder (`^buildx_buildkit_`, outside the budget count) and containers labelled `io.tralmor.manager-admission=exempt`;
- writes each decision to `/var/lib/manager-admission-guard/decisions.jsonl` and the journal.

The [ADR](../../docs/adr/manager_admission_guard_adr.md) gives the reasons and thresholds. Settings use the `MANAGER_ADMISSION_GUARD_` prefix (see `cli.py`).

Run the tests off the manager: `uv run --frozen --project tools/manager-admission-guard pytest tools/manager-admission-guard/tests`.

## Install or upgrade (root, on the manager)

```sh
set -eu
install -d -m 0755 /opt/manager-admission-guard
cp -r pyproject.toml uv.lock .python-version src deploy /opt/manager-admission-guard/
cd /opt/manager-admission-guard
UV_LINK_MODE=copy UV_PYTHON_INSTALL_DIR=/opt/manager-admission-guard/.python \
  UV_PROJECT_ENVIRONMENT=/opt/manager-admission-guard/.venv \
  uv sync --frozen --reinstall --no-dev --python 3.13 --managed-python
install -m 0644 deploy/manager-admission-guard.service /etc/systemd/system/manager-admission-guard.service
install -d -m 0755 /etc/systemd/system/user.slice.d
install -m 0644 deploy/user-slice-weight.conf /etc/systemd/system/user.slice.d/50-manager-cpu-weight.conf
systemctl daemon-reload
systemctl enable --now manager-admission-guard.service
cat /sys/fs/cgroup/user.slice/cpu.weight   # expect 20
```

Verify with a throwaway container: `docker run --rm --name pgtest-guard-check alpine sleep 60` must stop within seconds and leave a `refuse` row; `docker run -d --name guard-cap-check alpine sleep 60` must show `HostConfig.Memory=1073741824` and an `admit` row.

## Rollback

```sh
systemctl disable --now manager-admission-guard.service
rm /etc/systemd/system/user.slice.d/50-manager-cpu-weight.conf
systemctl daemon-reload
systemctl set-property --runtime user.slice CPUWeight=100 IOWeight=100
```

Caps already applied stay on their containers until they exit.
