#!/bin/sh
# Runs inside the backup container:
#   daily           back up after each market day until stopped; test the backup on Sundays
#   now             back up once
#   test            restore the newest backup into a temporary database and check it
#   restore FILE    restore into a new, empty system
set -eu
umask 077
export TZ=IST-5:30
KEEP=14
TIME=1730

newest() { ls -1 /backups/*.dump 2>/dev/null | tail -1; }

backup() {
  file="/backups/trading-$(date +%F).dump"
  pg_dump --format=custom --compress=zstd --dbname=trading --file="$file.part"
  mv "$file.part" "$file" # so an interrupted backup never looks complete
  ls -1 /backups/*.dump | head -n -"$KEEP" | xargs -r rm --
  echo "saved $file ($(du -h "$file" | cut -f1))"
}

restore_into() {
  psql -qX --set=ON_ERROR_STOP=1 --dbname="$1" --output=/dev/null \
    -c "CREATE EXTENSION IF NOT EXISTS timescaledb" -c "SELECT timescaledb_pre_restore()"
  pg_restore --exit-on-error --no-owner --dbname="$1" "$2"
  psql -qX --set=ON_ERROR_STOP=1 --dbname="$1" --output=/dev/null \
    -c "SELECT timescaledb_post_restore()" -c "ANALYZE"
}

count() { psql -qXAt --dbname="$1" -c "SELECT count(*) FROM $2"; }

test_newest() {
  file=$(newest)
  [ -n "$file" ] || { echo "no backup to test" >&2; return 1; }
  dropdb --if-exists --force restore_test
  createdb --template=template0 restore_test
  restore_into restore_test "$file"
  [ "$(psql -qXAt -d restore_test -c 'SELECT version_num FROM alembic_version')" ]
  echo "$file restored. Rows in the backup, and in the live database now:"
  for table in users instruments broker_symbols candles_1m candles_3m option_snapshots; do
    printf '%-20s %12s %12s\n' "$table" "$(count restore_test "$table")" "$(count trading "$table")"
  done
  dropdb --force restore_test
}

case "${1:-}" in
  daily)
    trap 'exit 0' TERM INT
    while true; do
      if [ -z "$(newest)" ] ||
        { [ "$(date +%H%M)" -ge "$TIME" ] && [ ! -e "/backups/trading-$(date +%F).dump" ]; }; then
        # Run separately, so that a failure is reported and tried again, not fatal.
        sh "$0" now || echo "BACKUP FAILED; trying again in 5 minutes" >&2
        if [ "$(date +%u)" = 7 ]; then
          sh "$0" test || echo "BACKUP TEST FAILED" >&2
        fi
      fi
      sleep 300 & wait $!
    done
    ;;
  now) backup ;;
  test) test_newest ;;
  restore)
    if [ "$(psql -qXAt -d trading -c "SELECT to_regclass('public.alembic_version') IS NULL")" != t ]; then
      echo "This system already has data, so nothing was restored. See the README." >&2
      exit 1
    fi
    restore_into trading "/backups/$(basename "$2")"
    echo "restored $2"
    ;;
  *) sed -n '2,6p' "$0" >&2; exit 2 ;;
esac
