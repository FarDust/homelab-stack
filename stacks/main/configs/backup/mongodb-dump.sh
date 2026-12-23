#!/bin/bash
# Daily logical MongoDB dump into the node backup spool, picked up by volume-backup.
# As decided in docs/adr/node_volume_restic_backup_adr.md
#
# Modes:
#   serve   wait for MD_DUMP_TIME (HH:MM UTC) each day, then run
#   run     one gzip archive dump plus per-collection counts for the restore comparison
set -euo pipefail
umask 077

SPOOL=${MD_SPOOL_DIR:-/spool}
HOST=${MD_HOST:?MD_HOST is required}
PORT=${MD_PORT:-27017}
USER_NAME=${MD_USERNAME:?MD_USERNAME is required}
PASSWORD_FILE=${MD_PASSWORD_FILE:?MD_PASSWORD_FILE is required}
METRICS_FILE=${MD_METRICS_FILE:-/metrics/mongodb_dump.prom}

log() { printf '%s mongodb-dump: %s\n' "$(date -u +%FT%TZ)" "$*"; }

emit_metrics() {
  local ok=$1 bytes=$2 prev=0 now
  now=$(date +%s)
  [ -s "$SPOOL/.last-success" ] && read -r prev < "$SPOOL/.last-success"
  [ "$ok" = 1 ] && { prev=$now; echo "$now" > "$SPOOL/.last-success"; }
  mkdir -p "$(dirname "$METRICS_FILE")"
  {
    echo '# HELP mongodb_dump_last_run_success 1 when the last logical dump succeeded.'
    echo '# TYPE mongodb_dump_last_run_success gauge'
    echo "mongodb_dump_last_run_success $ok"
    echo '# HELP mongodb_dump_last_success_timestamp_seconds Unix time of the last successful dump.'
    echo '# TYPE mongodb_dump_last_success_timestamp_seconds gauge'
    echo "mongodb_dump_last_success_timestamp_seconds $prev"
    echo '# HELP mongodb_dump_last_archive_bytes Size of the last successful archive.'
    echo '# TYPE mongodb_dump_last_archive_bytes gauge'
    echo "mongodb_dump_last_archive_bytes $bytes"
  } > "$METRICS_FILE.partial" && chmod 0644 "$METRICS_FILE.partial" && mv -f "$METRICS_FILE.partial" "$METRICS_FILE"  # node-exporter is not root; umask is 077
}

run_dump() {
  [ -s "$PASSWORD_FILE" ] || { log "ERROR: password file missing"; emit_metrics 0 0; return 1; }
  local archive="$SPOOL/mongodb.archive.gz" counts="$SPOOL/mongodb.counts.json"
  # The password reaches mongodump through --config on a pipe, never argv or the environment.
  if ! printf 'password: "%s"\n' "$(cat "$PASSWORD_FILE")" \
      | mongodump --quiet --config=/dev/stdin --host "$HOST" --port "$PORT" --username "$USER_NAME" \
          --authenticationDatabase admin --gzip --archive="$archive.partial"; then
    rm -f "$archive.partial"; log "ERROR: mongodump failed"; emit_metrics 0 0; return 1
  fi
  gzip -t "$archive.partial" || { rm -f "$archive.partial"; log "ERROR: archive fails gzip -t"; emit_metrics 0 0; return 1; }
  MD_PASSWORD_FILE=$PASSWORD_FILE MD_USERNAME=$USER_NAME mongosh --quiet --nodb --eval "
    const pw = fs.readFileSync(process.env.MD_PASSWORD_FILE, 'utf8').trim();
    const m = new Mongo('mongodb://$HOST:$PORT');
    m.getDB('admin').auth(process.env.MD_USERNAME, pw);
    const out = {};
    m.getDB('admin').adminCommand({listDatabases: 1}).databases.forEach(d => {
      if (['local', 'config'].includes(d.name)) return;
      const db = m.getDB(d.name);
      db.getCollectionNames().forEach(c => { out[d.name + '.' + c] = db.getCollection(c).countDocuments(); });
    });
    print(JSON.stringify(out));" > "$counts.partial" || { log "ERROR: count query failed"; emit_metrics 0 0; return 1; }
  mv -f "$archive.partial" "$archive" && mv -f "$counts.partial" "$counts" || { log "ERROR: publishing the dump failed"; emit_metrics 0 0; return 1; }
  local bytes; bytes=$(stat -c %s "$archive")
  emit_metrics 1 "$bytes"
  log "dump complete bytes=$bytes collections=$(grep -o '":' "$counts" | wc -l)"
}

seconds_until() {
  local now target
  now=$(date -u +%s)
  target=$(date -u -d "today ${1}" +%s)
  [ "$target" -gt "$now" ] || target=$(date -u -d "tomorrow ${1}" +%s)
  echo $(( target - now ))
}

case "${1:-}" in
  serve)
    at=${MD_DUMP_TIME:?MD_DUMP_TIME is required}
    mkdir -p "$SPOOL"
    [ -s "$SPOOL/mongodb.archive.gz" ] || run_dump || true
    while :; do
      wait_s=$(seconds_until "$at")
      log "next dump at $at UTC in ${wait_s}s"
      sleep "$wait_s"
      run_dump || true
    done
    ;;
  run) run_dump ;;
  *) echo "usage: $0 {serve|run}" >&2; exit 2 ;;
esac
