#!/bin/sh
# Encrypted off-host backup of node-local Docker volumes with restic.
# As decided in docs/adr/node_volume_restic_backup_adr.md
#
# Modes:
#   serve    run busybox crond with VB_BACKUP_SCHEDULE (backup) and VB_VERIFY_SCHEDULE (verify)
#   run      back up every volume mounted under VB_SOURCE_ROOT plus the database dump spool
#   verify   repository check, restore check of VB_VERIFY_TAGS, content check of VB_FDROID_TAGS, then retention
#            (forget --prune)
#   drill    content check of VB_FDROID_TAGS that reads every APK the signed index lists (after a change, on demand)
set -eu

SOURCE_ROOT=${VB_SOURCE_ROOT:-/source}
STABLE_ROOT=${VB_STABLE_ROOT:-/stable}
SPOOL_DIR=${VB_SPOOL_DIR:-/spool}
SPOOL_TAG=${VB_SPOOL_TAG:-database-dumps}
SPOOL_MAX_AGE=${VB_SPOOL_MAX_AGE_SECONDS:-93600}
QUIESCE=${VB_QUIESCE_SOURCES:-}
QUIESCE_ATTEMPTS=${VB_QUIESCE_ATTEMPTS:-5}
HOST_TAG=${VB_HOST:?VB_HOST is required}
METRICS_FILE=${VB_METRICS_FILE:-/metrics/node_volume_backup.prom}
PSI_FILE=${VB_PSI_FILE:-/proc/pressure/io}
PSI_MAX=${VB_PSI_MAX_AVG60:-60}
PSI_DEADLINE=${VB_PSI_DEADLINE_SECONDS:-5400}
VERIFY_ROOT=${VB_VERIFY_ROOT:-/verify}
VERIFY_TAGS=${VB_VERIFY_TAGS:-}
# Volumes that hold an F-Droid repository: too large for the restore tmpfs, so their files are streamed and compared
# with the SHA-256 values of the index. The weekly check reads this many APKs, a different window each week.
FDROID_TAGS=${VB_FDROID_TAGS:-}
FDROID_REPO=${VB_FDROID_REPO_DIR:-www/repo}
FDROID_SAMPLE=${VB_FDROID_SAMPLE:-8}
WORK_DIR=${VB_WORK_DIR:-/tmp}
READ_SUBSET=${VB_VERIFY_READ_SUBSET:-1/20}
KEEP_DAILY=${VB_KEEP_DAILY:-7}
KEEP_WEEKLY=${VB_KEEP_WEEKLY:-5}
KEEP_MONTHLY=${VB_KEEP_MONTHLY:-12}
STATE_DIR=${VB_STATE_DIR:-/state}
# Wait for other restic clients (manual restores, the other schedule) instead of failing on their lock.
export RESTIC_RETRY_LOCK=${VB_RETRY_LOCK:-2h}
ENV_FILE=/run/volume-backup.env
SELF=/scripts/volume-backup.sh

log() { printf '%s volume-backup: %s\n' "$(date -u +%FT%TZ)" "$*"; }

: "${RESTIC_REPOSITORY:?RESTIC_REPOSITORY is required}"
: "${RESTIC_PASSWORD_FILE:?RESTIC_PASSWORD_FILE is required}"
[ -s "$RESTIC_PASSWORD_FILE" ] || { log "ERROR: password file $RESTIC_PASSWORD_FILE is missing or empty"; exit 1; }

# Per-source state lives in small files so the metrics survive container restarts.
record() {
  # record <kind> <source> <ok 0|1>
  mkdir -p "$STATE_DIR"
  printf '%s %s\n' "$3" "$(date +%s)" > "$STATE_DIR/$1.$2.last"
  if [ "$3" = 1 ]; then date +%s > "$STATE_DIR/$1.$2.success"; fi
}

mounted_sources() {
  for dir in "$SOURCE_ROOT"/*; do if [ -d "$dir" ]; then printf '%s ' "$(basename "$dir")"; fi; done
}

# A renamed or removed source keeps its state file, but only configured sources are published: its last success would
# grow old and alert for ever. docs/adr/node_volume_restic_backup_adr.md
is_configured() {
  # is_configured <kind> <source>
  case "$1" in
    # Without any mount a removed source and a broken service look the same: publish everything.
    backup) [ -n "$mounted" ] || return 0; names="$mounted $SPOOL_TAG io-gate" ;;
    verify) names="repository retention $VERIFY_TAGS $FDROID_TAGS" ;;
    *) return 0 ;;
  esac
  # Split like the loops that read the same lists: at any blank, tab or newline.
  for known in $names; do [ "$known" != "$2" ] || return 0; done
  return 1
}

emit_metrics() {
  mkdir -p "$(dirname "$METRICS_FILE")" 2>/dev/null || return 0
  mounted=$(mounted_sources)
  tmp="$METRICS_FILE.partial"
  {
    echo '# HELP node_volume_backup_last_run_success 1 when the last attempt for this source and kind succeeded.'
    echo '# TYPE node_volume_backup_last_run_success gauge'
    echo '# HELP node_volume_backup_last_success_timestamp_seconds Unix time of the last successful attempt.'
    echo '# TYPE node_volume_backup_last_success_timestamp_seconds gauge'
    for f in "$STATE_DIR"/*.last; do
      [ -e "$f" ] || continue
      base=$(basename "$f" .last); kind=${base%%.*}; src=${base#*.}
      is_configured "$kind" "$src" || continue
      read -r ok _ < "$f"
      succ=0; [ -s "$STATE_DIR/$base.success" ] && read -r succ < "$STATE_DIR/$base.success"
      echo "node_volume_backup_last_run_success{host=\"$HOST_TAG\",kind=\"$kind\",source=\"$src\"} $ok"
      echo "node_volume_backup_last_success_timestamp_seconds{host=\"$HOST_TAG\",kind=\"$kind\",source=\"$src\"} $succ"
    done
    echo '# HELP node_volume_backup_source_bytes Bytes the source used on disk at its last successful backup.'
    echo '# TYPE node_volume_backup_source_bytes gauge'
    for f in "$STATE_DIR"/*.bytes; do
      [ -e "$f" ] || continue
      src=$(basename "$f" .bytes)
      is_configured backup "$src" || continue
      read -r bytes < "$f"
      echo "node_volume_backup_source_bytes{host=\"$HOST_TAG\",source=\"$src\"} $bytes"
    done
  } > "$tmp" && mv -f "$tmp" "$METRICS_FILE"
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

tree_digest() { (cd "$1" && find . -type f -exec sha256sum {} + | sort | sha256sum | cut -c1-64); }

# Copy a source twice and accept it only when both copies match: no write landed during the copy.
# Used for stores without an online snapshot API (OpenBao file storage).
stable_copy() {
  name=$1; dest="$STABLE_ROOT/$name"
  i=0
  while [ "$i" -lt "$QUIESCE_ATTEMPTS" ]; do
    i=$((i + 1))
    rm -rf "$dest" "$dest.check"
    mkdir -p "$dest" "$dest.check"
    # A failed copy (unreadable file) never counts as a match, even when both copies miss the same data.
    if cp -a "$SOURCE_ROOT/$name/." "$dest/" && cp -a "$SOURCE_ROOT/$name/." "$dest.check/" \
      && [ "$(tree_digest "$dest")" = "$(tree_digest "$dest.check")" ]; then
      rm -rf "$dest.check"; return 0
    fi
    log "$name changed or failed to copy (attempt $i); retrying"
    sleep 5
  done
  rm -rf "$dest" "$dest.check"
  return 1
}

backup_path() {
  # backup_path <tag> <path>; restic exit 3 (unreadable files) is a failure, not a partial success.
  out=$(nice -n 19 ionice -c3 restic backup --retry-lock "$RESTIC_RETRY_LOCK" --host "$HOST_TAG" --tag "$1" "$2" 2>&1) || { log "$1: restic failed: $(printf '%s' "$out" | tail -n 2 | tr '\n' ' ')"; return 1; }
  snap=$(printf '%s\n' "$out" | sed -n 's/^snapshot \([0-9a-f]*\) saved$/\1/p')
  [ -n "$snap" ] || { log "$1: restic reported no snapshot id"; return 1; }
  log "$1: snapshot $snap $(printf '%s\n' "$out" | grep '^Added' || true)"
}

record_size() {
  # record_size <source> <path>; no number is published when du cannot read the whole tree.
  if kib=$(du -sk "$2"); then echo $(( ${kib%%[!0-9]*} * 1024 )) > "$STATE_DIR/$1.bytes"; else log "ERROR: cannot size $1"; rm -f "$STATE_DIR/$1.bytes"; fi
}

run_backup() {
  failed=0
  wait_for_io_headroom || { log "ERROR: io pressure stayed above $PSI_MAX for ${PSI_DEADLINE}s"; record backup io-gate 0; emit_metrics; exit 1; }
  record backup io-gate 1
  found=0
  for dir in "$SOURCE_ROOT"/*; do
    [ -d "$dir" ] || continue
    name=$(basename "$dir"); found=$((found + 1))
    # An empty mount means the volume is missing on this node; never record an empty snapshot as success.
    if [ -z "$(ls -A "$dir")" ]; then log "ERROR: $name is empty"; record backup "$name" 0; failed=1; continue; fi
    path=$dir
    case " $QUIESCE " in
      *" $name "*) stable_copy "$name" || { log "ERROR: $name never quiesced"; record backup "$name" 0; failed=1; continue; }
                   path="$STABLE_ROOT/$name" ;;
    esac
    if backup_path "$name" "$path"; then record backup "$name" 1; record_size "$name" "$path"; else record backup "$name" 0; failed=1; fi
    rm -rf "${STABLE_ROOT:?}/$name"
  done
  [ "$found" -gt 0 ] || { log "ERROR: no sources under $SOURCE_ROOT"; failed=1; }
  if [ -d "$SPOOL_DIR" ]; then
    stale=0
    for f in $(find "$SPOOL_DIR" -type f ! -name '.*'); do
      age=$(( $(date +%s) - $(stat -c %Y "$f") ))
      [ "$age" -le "$SPOOL_MAX_AGE" ] || { log "ERROR: spool file $(basename "$f") is ${age}s old"; stale=1; }
      case "$f" in *.gz) gzip -t "$f" || { log "ERROR: $(basename "$f") fails gzip -t"; stale=1; } ;; esac
    done
    if [ "$stale" = 0 ] && backup_path "$SPOOL_TAG" "$SPOOL_DIR"; then record backup "$SPOOL_TAG" 1; else record backup "$SPOOL_TAG" 0; failed=1; fi
  fi
  emit_metrics
  [ "$failed" = 0 ] || exit 1
  log "backup complete"
}

snapshot_sha256() {
  # snapshot_sha256 <tag> <path>; a failed or partial dump gives no hash, never the hash of a truncated stream.
  rm -f "$WORK_DIR/dump.failed"
  { restic dump --retry-lock "$RESTIC_RETRY_LOCK" --host "$HOST_TAG" --tag "$1" latest "$2" 2>>"$WORK_DIR/fdroid.log" \
      || : > "$WORK_DIR/dump.failed"; } | sha256sum | cut -c1-64 > "$WORK_DIR/dump.sha256"
  [ ! -e "$WORK_DIR/dump.failed" ] && cat "$WORK_DIR/dump.sha256"
}

check_fdroid() {
  # check_fdroid <tag> <sample, 0 = every APK>
  # entry.json (its signed copy is entry.jar) names the index and its hash; the index names every APK and its hash.
  tag=$1; sample=$2; repo="$SOURCE_ROOT/$tag/$FDROID_REPO"
  : > "$WORK_DIR/fdroid.log"
  restic dump --retry-lock "$RESTIC_RETRY_LOCK" --host "$HOST_TAG" --tag "$tag" latest "$repo/entry.json" > "$WORK_DIR/entry.json" 2>>"$WORK_DIR/fdroid.log" \
    || { log "ERROR: $tag: no entry.json in the snapshot"; return 1; }
  restic dump --retry-lock "$RESTIC_RETRY_LOCK" --host "$HOST_TAG" --tag "$tag" latest "$repo/index-v2.json" > "$WORK_DIR/index.json" 2>>"$WORK_DIR/fdroid.log" \
    || { log "ERROR: $tag: no index-v2.json in the snapshot"; return 1; }
  want=$(tr -d ' \n\r\t' < "$WORK_DIR/entry.json" | grep -o '"name":"/index-v2.json","sha256":"[0-9a-f]\{64\}"' | grep -o '[0-9a-f]\{64\}') || want=
  [ -n "$want" ] && [ "$(sha256sum < "$WORK_DIR/index.json" | cut -c1-64)" = "$want" ] \
    || { log "ERROR: $tag: index-v2.json does not match entry.json"; return 1; }
  tr -d ' \n\r\t' < "$WORK_DIR/index.json" > "$WORK_DIR/index.min"
  grep -o '"name":"/[^"/]*\.apk","sha256":"[0-9a-f]\{64\}"' "$WORK_DIR/index.min" | sed 's/^"name":"\/\(.*\)","sha256":"\(.*\)"$/\2 \1/' | sort -u > "$WORK_DIR/apks" || true
  total=$(wc -l < "$WORK_DIR/apks")
  named=$(grep -o '"name":"/[^"]*\.apk"' "$WORK_DIR/index.min" | sort -u | wc -l)
  [ "$total" -gt 0 ] && [ "$total" -eq "$named" ] || { log "ERROR: $tag: read $total of the $named APKs the index names"; return 1; }
  restic ls --retry-lock "$RESTIC_RETRY_LOCK" --host "$HOST_TAG" --tag "$tag" latest "$repo" > "$WORK_DIR/files" 2>>"$WORK_DIR/fdroid.log" \
    || { log "ERROR: $tag: cannot list the snapshot"; return 1; }
  if [ "$sample" -eq 0 ] || [ "$sample" -ge "$total" ]; then sample=$total; first=0; else first=$(( $(date +%s) / 604800 * sample % total )); fi
  bad=0; row=0; read_apks=0
  while read -r sha apk; do
    offset=$(( (row - first + total) % total )); row=$((row + 1))
    grep -qxF "$repo/$apk" "$WORK_DIR/files" || { log "ERROR: $tag: $apk is in the index but not in the snapshot"; bad=1; continue; }
    [ "$offset" -lt "$sample" ] || continue
    got=$(snapshot_sha256 "$tag" "$repo/$apk" < /dev/null) || got="unreadable"
    if [ "$got" = "$sha" ]; then read_apks=$((read_apks + 1)); else log "ERROR: $tag: $apk is $got, the index says $sha"; bad=1; fi
  done < "$WORK_DIR/apks"
  [ "$bad" = 0 ] || return 1
  log "$tag: index matches entry.json, $total APKs present, $read_apks read back with the SHA-256 of the index"
}

verify_fdroid_tags() {
  # verify_fdroid_tags <sample>
  for tag in $FDROID_TAGS; do
    if check_fdroid "$tag" "$1"; then record verify "$tag" 1; else log "ERROR: $tag content check failed: $(tail -n 2 "$WORK_DIR/fdroid.log" | tr '\n' ' ')"; record verify "$tag" 0; failed=1; fi
  done
}

run_drill() {
  failed=0
  [ -n "$FDROID_TAGS" ] || { log "ERROR: VB_FDROID_TAGS is empty"; exit 1; }
  verify_fdroid_tags 0
  emit_metrics
  [ "$failed" = 0 ] || exit 1
  log "drill complete"
}

run_verify() {
  failed=0
  if restic check --retry-lock "$RESTIC_RETRY_LOCK" --read-data-subset="$READ_SUBSET" >/tmp/check.log 2>&1; then record verify repository 1; else log "ERROR: restic check: $(tail -n 3 /tmp/check.log | tr '\n' ' ')"; record verify repository 0; failed=1; fi
  for tag in $VERIFY_TAGS; do
    rm -rf "${VERIFY_ROOT:?}/$tag"
    if restic restore --retry-lock "$RESTIC_RETRY_LOCK" latest --host "$HOST_TAG" --tag "$tag" --target "$VERIFY_ROOT/$tag" --sparse --verify >/tmp/restore.log 2>&1 \
      && [ -n "$(find "$VERIFY_ROOT/$tag" -type f | head -n 1)" ]; then
      log "$tag: restored and verified $(find "$VERIFY_ROOT/$tag" -type f | wc -l) files"
      record verify "$tag" 1
    else
      log "ERROR: $tag restore check failed: $(tail -n 2 /tmp/restore.log | tr '\n' ' ')"; record verify "$tag" 0; failed=1
    fi
    rm -rf "${VERIFY_ROOT:?}/$tag"
  done
  verify_fdroid_tags "$FDROID_SAMPLE"
  # Retention runs only after a clean check, so a damaged repository is never pruned further.
  if [ "$failed" = 0 ]; then
    if restic forget --retry-lock "$RESTIC_RETRY_LOCK" --host "$HOST_TAG" --group-by host,tags --keep-daily "$KEEP_DAILY" --keep-weekly "$KEEP_WEEKLY" --keep-monthly "$KEEP_MONTHLY" --prune >/tmp/forget.log 2>&1; then
      record verify retention 1
    else
      log "ERROR: forget/prune: $(tail -n 2 /tmp/forget.log | tr '\n' ' ')"; record verify retention 0; failed=1
    fi
  fi
  emit_metrics
  [ "$failed" = 0 ] || exit 1
  log "verify complete"
}

case "${1:-}" in
  serve)
    : "${VB_BACKUP_SCHEDULE:?VB_BACKUP_SCHEDULE is required}"
    : "${VB_VERIFY_SCHEDULE:?VB_VERIFY_SCHEDULE is required}"
    env | grep -E '^(VB_|RESTIC_|GOOGLE_)' | grep -v PASSWORD_COMMAND | sed "s/^\([^=]*\)=\(.*\)$/export \1='\2'/" > "$ENV_FILE"
    mkdir -p /etc/crontabs
    {
      printf '%s . %s; /bin/sh %s run > /proc/1/fd/1 2>&1\n' "$VB_BACKUP_SCHEDULE" "$ENV_FILE" "$SELF"
      printf '%s . %s; /bin/sh %s verify > /proc/1/fd/1 2>&1\n' "$VB_VERIFY_SCHEDULE" "$ENV_FILE" "$SELF"
    } > "/etc/crontabs/$(id -un)"
    emit_metrics
    log "serving backup='$VB_BACKUP_SCHEDULE' verify='$VB_VERIFY_SCHEDULE'"
    exec crond -f -l 8 -L /dev/stdout
    ;;
  run) run_backup ;;
  verify) run_verify ;;
  drill) run_drill ;;
  *) echo "usage: $0 {serve|run|verify|drill}" >&2; exit 2 ;;
esac
