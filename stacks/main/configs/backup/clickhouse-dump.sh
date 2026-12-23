#!/bin/bash
# Daily logical dump of the user databases in ClickHouse (schemas plus Native data), skipping the
# system log tables, into the node backup spool. As decided in docs/adr/node_volume_restic_backup_adr.md
#
# Modes:
#   serve   wait for CD_DUMP_TIME (HH:MM UTC) each day, then run
#   run     one dump into $CD_SPOOL_DIR/clickhouse
set -euo pipefail
umask 077

SPOOL=${CD_SPOOL_DIR:-/spool}
OUT="$SPOOL/clickhouse"
METRICS_FILE=${CD_METRICS_FILE:-/metrics/clickhouse_dump.prom}
: "${CLICKHOUSE_HOST:?CLICKHOUSE_HOST is required}"
: "${CLICKHOUSE_USER:?CLICKHOUSE_USER is required}"
PASSWORD_FILE=${CD_PASSWORD_FILE:?CD_PASSWORD_FILE is required}

log() { printf '%s clickhouse-dump: %s\n' "$(date -u +%FT%TZ)" "$*"; }

emit_metrics() {
  local ok=$1 bytes=$2 prev=0
  [ -s "$SPOOL/.clickhouse-last-success" ] && read -r prev < "$SPOOL/.clickhouse-last-success"
  [ "$ok" = 1 ] && { prev=$(date +%s); echo "$prev" > "$SPOOL/.clickhouse-last-success"; }
  {
    echo '# HELP clickhouse_dump_last_run_success 1 when the last logical dump succeeded.'
    echo '# TYPE clickhouse_dump_last_run_success gauge'
    echo "clickhouse_dump_last_run_success $ok"
    echo '# HELP clickhouse_dump_last_success_timestamp_seconds Unix time of the last successful dump.'
    echo '# TYPE clickhouse_dump_last_success_timestamp_seconds gauge'
    echo "clickhouse_dump_last_success_timestamp_seconds $prev"
    echo '# HELP clickhouse_dump_last_bytes Size of the last successful dump.'
    echo '# TYPE clickhouse_dump_last_bytes gauge'
    echo "clickhouse_dump_last_bytes $bytes"
  } > "$METRICS_FILE.partial" && chmod 0644 "$METRICS_FILE.partial" && mv -f "$METRICS_FILE.partial" "$METRICS_FILE"  # node-exporter is not root; umask is 077
}

ch() {
  # The password reaches clickhouse-client through its environment, never argv.
  CLICKHOUSE_PASSWORD=$(tr -d '\n' < "$PASSWORD_FILE") clickhouse-client --host "$CLICKHOUSE_HOST" "$@"
}

# Callers test this function with ||, which switches errexit off inside it: every step returns explicitly.
run_dump() {
  local tmp="$OUT.partial" db t engine
  rm -rf "$tmp" && mkdir -p "$tmp" || return 1
  ch -q "SELECT database, name, engine FROM system.tables WHERE database NOT IN ('system','INFORMATION_SCHEMA','information_schema') AND NOT is_temporary ORDER BY database, name FORMAT TSV" > "$tmp/tables.tsv" || return 1
  : > "$tmp/schema.sql" && : > "$tmp/counts.tsv" || return 1
  while IFS=$'\t' read -r db t engine; do
    ch -q "SHOW CREATE TABLE \`$db\`.\`$t\` FORMAT TSVRaw" >> "$tmp/schema.sql" || return 1
    printf ';\n' >> "$tmp/schema.sql"
    case "$engine" in
      *MergeTree|Log|TinyLog|StripeLog|Memory)
        ch -q "SELECT * FROM \`$db\`.\`$t\` FORMAT Native" | gzip -c > "$tmp/$db.$t.native.gz" || return 1
        # Count the rows in the written file, not the live table, so the count matches the dump exactly.
        # An empty table exports an empty stream, which clickhouse-local cannot read: that is 0 rows.
        if [ "$(gzip -dc "$tmp/$db.$t.native.gz" | head -c 1 | wc -c)" = 0 ]; then
          rows=0
        else
          rows=$(gzip -dc "$tmp/$db.$t.native.gz" | clickhouse-local --input-format Native -q "SELECT count() FROM table") || return 1
        fi
        printf '%s.%s\t%s\n' "$db" "$t" "$rows" >> "$tmp/counts.tsv" ;;
    esac
  done < "$tmp/tables.tsv"
  for f in "$tmp"/*.gz; do [ ! -e "$f" ] || gzip -t "$f" || return 1; done
  rm -rf "$OUT" && mv "$tmp" "$OUT" || return 1
  local bytes; bytes=$(du -sb "$OUT" | cut -f1)
  emit_metrics 1 "$bytes"
  log "dump complete tables=$(wc -l < "$OUT/tables.tsv") bytes=$bytes"
}

seconds_until() {
  local now target
  now=$(date -u +%s)
  target=$(date -u -d "today ${1}" +%s)
  [ "$target" -gt "$now" ] || target=$(date -u -d "tomorrow ${1}" +%s)
  echo $(( target - now ))
}

attempt() { run_dump || { log "ERROR: dump failed"; rm -rf "$OUT.partial"; emit_metrics 0 0; return 1; }; }

case "${1:-}" in
  serve)
    at=${CD_DUMP_TIME:?CD_DUMP_TIME is required}
    [ -d "$OUT" ] || attempt || true
    while :; do
      wait_s=$(seconds_until "$at")
      log "next dump at $at UTC in ${wait_s}s"
      sleep "$wait_s"
      attempt || true
    done
    ;;
  run) attempt ;;
  *) echo "usage: $0 {serve|run}" >&2; exit 2 ;;
esac
