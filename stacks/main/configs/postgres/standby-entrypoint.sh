#!/bin/bash
# Start a PostgreSQL streaming standby: prepare the primary, clone it once, then follow it.
# As decided in docs/adr/keycloak_db_standby_adr.md
set -euo pipefail
: "${PGDATA:?}" "${PRIMARY_HOST:?}" "${PRIMARY_SUPERUSER:?}" "${PRIMARY_DB:?}" "${PRIMARY_PASSWORD_FILE:?}"
: "${REPLICATION_USER:?}" "${REPLICATION_SLOT:?}" "${REPLICATION_PASSWORD_FILE:?}" "${MAX_SLOT_WAL_KEEP_SIZE:?}"

passfile=/tmp/standby.pgpass
# The kernel does not let root overwrite a file of another user in /tmp (fs.protected_regular), so replace it.
rm -f "$passfile"
(umask 077; printf '*:*:*:%s:%s\n' "$REPLICATION_USER" "$(<"$REPLICATION_PASSWORD_FILE")" > "$passfile")
chown postgres:postgres "$passfile"
conninfo="host=$PRIMARY_HOST port=5432 user=$REPLICATION_USER passfile=$passfile application_name=$REPLICATION_SLOT connect_timeout=5 keepalives_idle=30"

# Safe to repeat, and it only reloads the primary. The WAL limit protects the primary's disk while the standby is away.
prepare_primary() {
  PGPASSWORD="$(<"$PRIMARY_PASSWORD_FILE")" REPLICATION_PASSWORD="$(<"$REPLICATION_PASSWORD_FILE")" PGCONNECT_TIMEOUT=5 \
    psql -X -q -At -v ON_ERROR_STOP=1 -h "$PRIMARY_HOST" -U "$PRIMARY_SUPERUSER" -d "$PRIMARY_DB" \
    -v role="$REPLICATION_USER" -v slot="$REPLICATION_SLOT" -v keep="$MAX_SLOT_WAL_KEEP_SIZE" >/dev/null <<'SQL'
\getenv password REPLICATION_PASSWORD
SET log_statement = none;
SET log_min_error_statement = panic;
SELECT format('CREATE ROLE %I LOGIN REPLICATION', :'role')
 WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = :'role') \gexec
ALTER ROLE :"role" WITH LOGIN REPLICATION PASSWORD :'password';
GRANT pg_monitor TO :"role";
SELECT pg_create_physical_replication_slot(:'slot', true)
 WHERE NOT EXISTS (SELECT FROM pg_replication_slots WHERE slot_name = :'slot');
ALTER SYSTEM SET max_slot_wal_keep_size = :'keep';
SELECT format('COPY (SELECT %L) TO PROGRAM %L', format('host replication %s samenet scram-sha-256', :'role'), 'cat >> "$PGDATA/pg_hba.conf"')
 WHERE NOT EXISTS (SELECT FROM pg_hba_file_rules WHERE 'replication' = ANY (database) AND :'role' = ANY (user_name)) \gexec
SELECT pg_reload_conf();
SQL
}

if [ ! -s "$PGDATA/PG_VERSION" ]; then
  # Clone next to the data directory and rename, so an interrupted clone is never started as a database.
  clone="$PGDATA.clone"
  install -d -o postgres -g postgres -m 700 "$(dirname "$PGDATA")"
  # Every try costs the primary a reload, a checkpoint and a full copy, so wait longer after each failure.
  delay=15
  until rm -rf "$clone" && prepare_primary &&
    gosu postgres pg_basebackup --dbname="$conninfo" --pgdata="$clone" --slot="$REPLICATION_SLOT" --wal-method=stream --checkpoint=fast; do
    echo "standby: cannot clone $PRIMARY_HOST yet, next try in $delay s" >&2
    sleep "$delay"
    delay=$((delay * 2 > 300 ? 300 : delay * 2))
  done
  gosu postgres touch "$clone/standby.signal"
  mv "$clone" "$PGDATA"
fi

# Only the clone step creates standby.signal and promotion removes it, so a promoted server stays primary after a restart.
exec docker-entrypoint.sh postgres -c "primary_conninfo=$conninfo" -c "primary_slot_name=$REPLICATION_SLOT"
