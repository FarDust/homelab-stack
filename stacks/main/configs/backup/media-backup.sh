#!/bin/sh
# Append-only encrypted off-host backup of the media disk with restic.
# As decided in docs/adr/node_media_restic_backup_adr.md
#
# Modes:
#   serve    run busybox crond with MB_BACKUP_SCHEDULE, MB_CHECK_SCHEDULE and MB_RESTORE_SCHEDULE
#   run      one snapshot of MB_SOURCE (monthly)
#   check    `restic check` on the repository metadata only (monthly); never a full data read
#   restore  restore one small, old file from the newest snapshot and compare its checksum (quarterly)
#
# The repository is reached through the append-only `rclone serve restic` server (Coldline objects),
# so this script holds no delete path: there is no forget or prune here, by design.
set -eu

SOURCE=${MB_SOURCE:-/source}
HOST_TAG=${MB_HOST:?MB_HOST is required}
TAG=${MB_TAG:-media}
STATE_DIR=${MB_STATE_DIR:-/state}
METRICS_FILE=${MB_METRICS_FILE:-/metrics/node_media_backup.prom}
PSI_FILE=${MB_PSI_FILE:-/proc/pressure/io}
PSI_MAX=${MB_PSI_MAX_AVG60:-60}
PSI_DEADLINE=${MB_PSI_DEADLINE_SECONDS:-5400}
SERVER=${MB_SERVER_ADDR:-127.0.0.1 18094}
SERVER_DEADLINE=${MB_SERVER_DEADLINE_SECONDS:-300}
PACK_SIZE=${MB_PACK_SIZE_MIB:-32}
VERIFY_ROOT=${MB_VERIFY_ROOT:-/verify}
MIN_FILE_BYTES=${MB_RESTORE_MIN_BYTES:-4096}
MAX_FILE_BYTES=${MB_RESTORE_MAX_BYTES:-1048576}
MIN_FILE_AGE_DAYS=${MB_RESTORE_MIN_AGE_DAYS:-30}
# Cap on the upload rate, which also bounds how fast the failing source disk is read (KiB/s; the
# scheduler of the disk is mq-deadline, so the idle I/O class does not throttle it).
LIMIT_UPLOAD=${MB_LIMIT_UPLOAD_KIB:-24576}
# Wait for another restic client (a manual restore) instead of failing on its lock.
export RESTIC_RETRY_LOCK=${MB_RETRY_LOCK:-2h}
ENV_FILE=/run/media-backup.env
SELF=/scripts/media-backup.sh

log() { printf '%s media-backup: %s\n' "$(date -u +%FT%TZ)" "$*"; }

: "${RESTIC_REPOSITORY:?RESTIC_REPOSITORY is required}"
: "${RESTIC_PASSWORD_FILE:?RESTIC_PASSWORD_FILE is required}"
[ -s "$RESTIC_PASSWORD_FILE" ] || { log "ERROR: password file $RESTIC_PASSWORD_FILE is missing or empty"; exit 1; }
# Temporary packs belong on the Docker volume; without TMPDIR restic would fall back to the full root filesystem.
: "${TMPDIR:?TMPDIR is required (a directory on the Docker volume)}"
mkdir -p "$TMPDIR" || { log "ERROR: cannot create TMPDIR $TMPDIR"; exit 1; }

# State lives in small files so the metrics survive container restarts.
# record <kind> <outcome ok|partial|failed> [duration seconds]
record() {
  mkdir -p "$STATE_DIR"
  ok=0; partial=0
  case "$2" in ok) ok=1 ;; partial) partial=1 ;; esac
  printf '%s %s %s %s\n' "$ok" "$(date +%s)" "$partial" "${3:-0}" > "$STATE_DIR/$1.last"
  if [ "$ok" = 1 ]; then date +%s > "$STATE_DIR/$1.success"; fi
}

emit_metrics() {
  mkdir -p "$(dirname "$METRICS_FILE")" 2>/dev/null || return 0
  tmp="$METRICS_FILE.partial"
  {
    echo '# HELP node_media_backup_last_run_success 1 when the last attempt of this kind completed with no error.'
    echo '# TYPE node_media_backup_last_run_success gauge'
    echo '# HELP node_media_backup_last_run_partial 1 when the last backup saved a snapshot that lacks unreadable files.'
    echo '# TYPE node_media_backup_last_run_partial gauge'
    echo '# HELP node_media_backup_last_success_timestamp_seconds Unix time of the last successful attempt of this kind.'
    echo '# TYPE node_media_backup_last_success_timestamp_seconds gauge'
    echo '# HELP node_media_backup_last_duration_seconds Duration of the last attempt of this kind.'
    echo '# TYPE node_media_backup_last_duration_seconds gauge'
    for f in "$STATE_DIR"/*.last; do
      [ -e "$f" ] || continue
      kind=$(basename "$f" .last)
      read -r ok _ partial dur < "$f"
      succ=0; [ -s "$STATE_DIR/$kind.success" ] && read -r succ < "$STATE_DIR/$kind.success"
      echo "node_media_backup_last_run_success{host=\"$HOST_TAG\",kind=\"$kind\"} $ok"
      echo "node_media_backup_last_run_partial{host=\"$HOST_TAG\",kind=\"$kind\"} $partial"
      echo "node_media_backup_last_success_timestamp_seconds{host=\"$HOST_TAG\",kind=\"$kind\"} $succ"
      echo "node_media_backup_last_duration_seconds{host=\"$HOST_TAG\",kind=\"$kind\"} $dur"
    done
  } > "$tmp" && chmod 0644 "$tmp" && mv -f "$tmp" "$METRICS_FILE"
}

# Wait for the observed condition (host I/O pressure below threshold); the deadline only bounds the wait.
wait_for_io_headroom() {
  [ -r "$PSI_FILE" ] || { log "PSI unavailable at $PSI_FILE; continuing without gate"; return 0; }
  start=$(date +%s)
  while :; do
    avg60=$(awk '/^some /{for(i=1;i<=NF;i++) if($i ~ /^avg60=/){sub("avg60=","",$i); print int($i)}}' "$PSI_FILE")
    [ "${avg60:-0}" -le "$PSI_MAX" ] && { log "io pressure some avg60=${avg60:-0} <= $PSI_MAX"; return 0; }
    [ $(( $(date +%s) - start )) -lt "$PSI_DEADLINE" ] || return 1
    sleep 30
  done
}

# The append-only rclone server is a separate service; wait until it listens.
wait_for_server() {
  start=$(date +%s)
  # shellcheck disable=SC2086 # host and port are two words on purpose
  until nc -z $SERVER; do
    [ $(( $(date +%s) - start )) -lt "$SERVER_DEADLINE" ] || return 1
    sleep 5
  done
}

# A missing repository is an error: initialising needs both keys and is a deliberate, one-time action.
ensure_repository() {
  wait_for_server || { log "ERROR: repository server $SERVER did not answer within ${SERVER_DEADLINE}s"; return 1; }
  restic cat config >/dev/null 2>&1 || { log "ERROR: repository $RESTIC_REPOSITORY is missing or the key does not open it"; return 1; }
}

run_backup() {
  started=$(date +%s)
  ensure_repository || { record backup failed 0; emit_metrics; exit 1; }
  wait_for_io_headroom || { log "ERROR: io pressure stayed above $PSI_MAX for ${PSI_DEADLINE}s"; record backup failed 0; emit_metrics; exit 1; }
  # An empty mount means the disk is missing on this node; never record an empty snapshot as success.
  [ -n "$(ls -A "$SOURCE" 2>/dev/null)" ] || { log "ERROR: $SOURCE is empty or unreadable"; record backup failed 0; emit_metrics; exit 1; }
  mkdir -p "$STATE_DIR"
  out="$STATE_DIR/backup.out"; rcfile="$STATE_DIR/backup.rc"
  rm -f "$rcfile"
  log "backup of $SOURCE started"
  # nice and ionice idle class: the source disk is failing and shared with the stateful services.
  { rc=0
    nice -n 19 ionice -c3 restic backup --retry-lock "$RESTIC_RETRY_LOCK" --host "$HOST_TAG" --tag "$TAG" \
      --pack-size "$PACK_SIZE" --limit-upload "$LIMIT_UPLOAD" --read-concurrency 1 --exclude "$SOURCE/lost+found" "$SOURCE" || rc=$?
    echo "$rc" > "$rcfile"; } 2>&1 | tee "$out"
  rc=$(cat "$rcfile" 2>/dev/null || echo 1)
  dur=$(( $(date +%s) - started ))
  snap=$(sed -n 's/^snapshot \([0-9a-f]*\) saved$/\1/p' "$out" | tail -n 1)
  case "$rc" in
    0)
      if [ -n "$snap" ]; then log "snapshot $snap saved in ${dur}s"; record backup ok "$dur"
      else log "ERROR: restic exited 0 but reported no snapshot id"; record backup failed "$dur"; fi ;;
    3)
      # Unreadable files (the source disk reports uncorrectable reads): the snapshot exists but is incomplete.
      if [ -n "$snap" ]; then log "WARNING: snapshot $snap saved with unreadable files in ${dur}s"; record backup partial "$dur"
      else log "ERROR: restic exit 3 and no snapshot id"; record backup failed "$dur"; fi ;;
    *) log "ERROR: restic backup exit $rc: $(tail -n 2 "$out" | tr '\n' ' ')"; record backup failed "$dur" ;;
  esac
  emit_metrics
  [ "$rc" = 0 ] && [ -n "$snap" ] || exit 1
}

run_check() {
  started=$(date +%s)
  ensure_repository || { record check failed 0; emit_metrics; exit 1; }
  # Metadata only: --read-data would download every Coldline pack (retrieval and egress fees).
  if restic check --retry-lock "$RESTIC_RETRY_LOCK" >"$STATE_DIR/check.out" 2>&1; then
    log "restic check passed: $(tail -n 1 "$STATE_DIR/check.out")"; record check ok "$(( $(date +%s) - started ))"
  else
    log "ERROR: restic check: $(tail -n 3 "$STATE_DIR/check.out" | tr '\n' ' ')"; record check failed "$(( $(date +%s) - started ))"; emit_metrics; exit 1
  fi
  emit_metrics
}

# Pick a small regular file older than the age floor, so the source copy has not changed since the snapshot.
pick_file() {
  cutoff=$(date -u -d "@$(( $(date +%s) - MIN_FILE_AGE_DAYS * 86400 ))" +%F)
  restic ls -l --retry-lock "$RESTIC_RETRY_LOCK" latest --host "$HOST_TAG" --tag "$TAG" 2>"$STATE_DIR/ls.err" \
    | awk -v lo="$MIN_FILE_BYTES" -v hi="$MAX_FILE_BYTES" -v cut="$cutoff" \
        '$1 ~ /^-/ && $4 >= lo && $4 <= hi && $5 < cut { n++; print }' \
    | awk -v seed="$(date +%s)" 'BEGIN{srand(seed)} {l[NR]=$0} END{if(NR) print l[int(rand()*NR)+1]}' \
    | sed -E 's/^([^ ]+ +){6}//'
}

run_restore() {
  started=$(date +%s)
  ensure_repository || { record restore failed 0; emit_metrics; exit 1; }
  rm -rf "${VERIFY_ROOT:?}/restore"; mkdir -p "$VERIFY_ROOT/restore" "$STATE_DIR"
  path=$(pick_file)
  [ -n "$path" ] || { log "ERROR: no regular file of ${MIN_FILE_BYTES}-${MAX_FILE_BYTES} bytes older than ${MIN_FILE_AGE_DAYS} days in the newest snapshot (listing: $(tail -n 1 "$STATE_DIR/ls.err" 2>/dev/null))"; record restore failed 0; emit_metrics; exit 1; }
  # Escape glob characters so --include matches exactly this path.
  pattern=$(printf '%s' "$path" | sed 's/[][*?\\]/\\&/g')
  if restic restore latest --retry-lock "$RESTIC_RETRY_LOCK" --host "$HOST_TAG" --tag "$TAG" --target "$VERIFY_ROOT/restore" \
       --include "$pattern" --verify >"$STATE_DIR/restore.out" 2>&1 \
     && [ -f "$VERIFY_ROOT/restore$path" ]; then
    restored=$(sha256sum "$VERIFY_ROOT/restore$path" | cut -d' ' -f1)
    if original=$(sha256sum "$path" 2>"$STATE_DIR/source.err"); then original=${original%% *}; else original=unreadable; fi
    if [ "$restored" = "$original" ]; then
      log "restored $(stat -c %s "$VERIFY_ROOT/restore$path") bytes, sha256 ${restored} matches the source"; record restore ok "$(( $(date +%s) - started ))"
    else
      log "ERROR: restored file differs from the source copy (restored ${restored}, source ${original})"; record restore failed "$(( $(date +%s) - started ))"
      rm -rf "${VERIFY_ROOT:?}/restore"; emit_metrics; exit 1
    fi
  else
    log "ERROR: restore failed: $(tail -n 2 "$STATE_DIR/restore.out" | tr '\n' ' ')"; record restore failed "$(( $(date +%s) - started ))"
    rm -rf "${VERIFY_ROOT:?}/restore"; emit_metrics; exit 1
  fi
  rm -rf "${VERIFY_ROOT:?}/restore"
  emit_metrics
}

case "${1:-}" in
  serve)
    : "${MB_BACKUP_SCHEDULE:?MB_BACKUP_SCHEDULE is required}"
    : "${MB_CHECK_SCHEDULE:?MB_CHECK_SCHEDULE is required}"
    : "${MB_RESTORE_SCHEDULE:?MB_RESTORE_SCHEDULE is required}"
    env | grep -E '^(MB_|RESTIC_|TMPDIR|GOMAXPROCS)' | sed "s/^\([^=]*\)=\(.*\)$/export \1='\2'/" > "$ENV_FILE"
    mkdir -p /etc/crontabs
    {
      printf '%s . %s; /bin/sh %s run > /proc/1/fd/1 2>&1\n' "$MB_BACKUP_SCHEDULE" "$ENV_FILE" "$SELF"
      printf '%s . %s; /bin/sh %s check > /proc/1/fd/1 2>&1\n' "$MB_CHECK_SCHEDULE" "$ENV_FILE" "$SELF"
      printf '%s . %s; /bin/sh %s restore > /proc/1/fd/1 2>&1\n' "$MB_RESTORE_SCHEDULE" "$ENV_FILE" "$SELF"
    } > "/etc/crontabs/$(id -un)"
    emit_metrics
    log "serving backup='$MB_BACKUP_SCHEDULE' check='$MB_CHECK_SCHEDULE' restore='$MB_RESTORE_SCHEDULE'"
    exec crond -f -l 8 -L /dev/stdout
    ;;
  run) run_backup ;;
  check) run_check ;;
  restore) run_restore ;;
  *) echo "usage: $0 {serve|run|check|restore}" >&2; exit 2 ;;
esac
