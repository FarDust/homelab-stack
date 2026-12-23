#!/usr/bin/env bash
set -euo pipefail
printf '%s  %s\n' a227a277606837c2a6b4ac88ed4034c9d77f48e3a640f78582775f7aeee692c8 "${TEST_PRESSURE_GATE:?}" | sha256sum -c
bash -n "${TEST_PRESSURE_GATE:?}"
realpython=${TEST_PRESSURE_PYTHON:?}
root=$(mktemp -d /dev/shm/frost-pressure-gate-fixture-XXXXXX)
export HOME="$root" LANES_HOME="$root" LANES_WHO=pressure-fixture LANES_GC=0 LANES_SHM_GC=0
mkdir -p "$HOME/node-retention-pressure/.venv/bin"
ln -s "$realpython" "$HOME/node-retention-pressure/.venv/bin/python"
cat > "$HOME/node-retention-pressure/.venv/bin/node-retention-pressure" <<'FAKE'
#!/usr/bin/env bash
set -eu
policy=''
while [ "$#" -gt 0 ]; do
  case "$1" in --device) shift 2;; --policy-json) policy=$2; shift 2;; *) exit 2;; esac
done
jq -e '.shm_min_free_kb == 2621440 and .swapin_pages == 1280 and .await_limits_ms["dm-0"] > 0' <<< "$policy" >/dev/null
if [ "${FAKE_EXPECT_HEAVY:-0}" = 1 ]; then jq -e --arg a "$FAKE_DEVICE_A" --arg b "$FAKE_DEVICE_B" '.await_limits_ms | has("dm-0") and has($a) and has($b)' <<< "$policy" >/dev/null; fi
case ${FAKE_MODE:?} in
  pass) printf '{"assessment":"pressure-pass-only","observed_monotonic":%s}\n' "$("$HOME/node-retention-pressure/.venv/bin/python" -c 'import time; print(time.monotonic())')";;
  stale) echo '{"assessment":"pressure-pass-only","observed_monotonic":1}';;
  refuse) echo '{"assessment":"refused"}'; exit 75;;
  unknown) exit 2;;
  wrong75) echo '{"assessment":"pressure-pass-only"}'; exit 75;;
  invalid) echo 'not-json';;
  empty) :;;
  bad) echo '{"assessment":"observation-only"}';;
  timeout) sleep 10;;
esac
FAKE
chmod 700 "$HOME/node-retention-pressure/.venv/bin/node-retention-pressure"
. "${TEST_PRESSURE_GATE:?}"
LANES_SWAP_DEV=dm-0
LANES_ADMIT_WAIT_S=0
psi10() { echo 0; }; psi_full10() { echo 0; }; swapout_pages_5s() { echo 0; }
swap_free_kb() { echo 0; }; headroom_kb() { echo 10000000; }; shm_used_kb() { echo 0; }; shm_avail_kb() { echo 10000000; }; swap_await_ms() { echo 0; }
shadow_signals() { printf '"shadow":true'; }; _lanes_priority_who() { return 1; }; _lanes_cpu_policy() { LANES_CPU_W=40; LANES_CPU_Q=100; }
_lanes_room() { return 0; }; _lanes_where_fs() { echo tmpfs; }; lanes_where_dev() { echo tmpfs; }
lanes_ledger() { printf '%s\n' "$1" >> "$root/events"; }
lanes_reap_job_containers() { :; }; lanes_gc_hook() { :; }
before=$(cat /proc/self/oom_score_adj)
export FAKE_MODE=pass
lanes_admit cpu-heavy pressure-pass "$root/work" 1
[[ $(cat /proc/self/oom_score_adj) = "$before" ]]
grep -q '^start$' "$root/events"
: > "$root/events"
export FAKE_EXPECT_HEAVY=1
export FAKE_DEVICE_A=$(basename "$(readlink -f /dev/mapper/vg1-tmp)")
export FAKE_DEVICE_B=$(basename "$(readlink -f /dev/mapper/vg1-docker)")
io_heavy_await_ms() { echo 0; }
lanes_admit io-heavy pressure-io-pass "$root/work" 1
grep -q '^start$' "$root/events"
unset FAKE_EXPECT_HEAVY
for FAKE_MODE in refuse unknown bad stale timeout wrong75 invalid empty; do
  export FAKE_MODE
  : > "$root/events"
  if lanes_admit cpu-heavy "pressure-$FAKE_MODE" "$root/work" 1; then echo "unexpected admission: $FAKE_MODE" >&2; exit 1; fi
  if grep -q '^start$' "$root/events"; then echo "unexpected ledger start: $FAKE_MODE" >&2; exit 1; fi
done
printf 'fixture=pass root=%s\n' "$root"
