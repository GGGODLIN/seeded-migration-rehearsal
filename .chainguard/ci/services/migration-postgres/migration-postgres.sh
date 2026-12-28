#!/bin/sh
# Self-authored MIT PostgreSQL 18 service runner for Chainguard Checks.
# Uses /var/tmp (disk-backed, never RAM-backed /tmp), verifies readiness via
# real `SELECT 1` query, and keeps raw daemon logs off public GitHub stdout.
set -eu

PGDATA="${PGDATA:-/var/tmp/smr-pgdata}"
PGPORT="${PGPORT:-5432}"
PGUSER="${PGUSER:-postgres}"
SMR_PG_LOG="${SMR_PG_LOG:-/var/tmp/smr-postgres-service.log}"
export PGDATA PGPORT PGUSER

# BusyBox date has no sub-second format, and a warm start takes under a second.
now_ms() {
  if [ -r /proc/uptime ]; then
    awk '{ printf "%d", $1 * 1000 }' /proc/uptime
  else
    echo $(( $(date +%s) * 1000 ))
  fi
}

START_MS="$(now_ms)"
log_phase() {
  phase="$1"
  rc="$2"
  elapsed_ms=$(( $(now_ms) - START_MS ))
  printf 'service=postgres phase=%s elapsed_ms=%s rc=%s\n' "$phase" "$elapsed_ms" "$rc"
}

# The platform ends the Check as soon as its service exits,
# so this script is the only place that can tell the reader what happened.
fail_service() {
  log_phase "$1" "$2"
  echo '::error::ERROR_SERVICE: PostgreSQL stopped before the rehearsal finished, so your SQL was not judged. Rerun the Check.'
  echo '::sandbox-summary::'
  echo '### Seeded Migration Rehearsal (postgres) — NOT FINISHED (ERROR_SERVICE)'
  echo "PostgreSQL stopped during \`$1\`, before the rehearsal finished. This result says nothing about your SQL. Rerun the Check."
  echo '::end-sandbox-summary::'
  exit 1
}

run_as_pg() {
  if [ "$(id -u)" = 0 ]; then
    su-exec postgres "$@"
  else
    "$@"
  fi
}

mkdir -p "$PGDATA" "$(dirname "$SMR_PG_LOG")"
: > "$SMR_PG_LOG"
if [ "$(id -u)" = 0 ]; then
  id postgres >/dev/null 2>&1 || adduser -S -D -H -s /bin/sh postgres
  chown -R postgres "$PGDATA"
  chmod 700 "$PGDATA"
  chown postgres "$SMR_PG_LOG"
fi

if [ ! -f "$PGDATA/PG_VERSION" ]; then
  log_phase initdb 0
  if ! run_as_pg initdb --no-sync --pgdata="$PGDATA" --username="$PGUSER" --auth=trust --encoding=UTF8 --locale=C >>"$SMR_PG_LOG" 2>&1; then
    fail_service initdb 1
  fi
fi

log_phase start 0
run_as_pg postgres -D "$PGDATA" -h 127.0.0.1 -p "$PGPORT" -k "$PGDATA" -c fsync=off -c synchronous_commit=off -c full_page_writes=off >>"$SMR_PG_LOG" 2>&1 &
daemon=$!

trap 'kill "$daemon" 2>/dev/null || true' EXIT
trap 'log_phase exit 143; exit 1' HUP INT TERM

attempts=0
ready=0
while [ "$attempts" -lt 300 ]; do
  if ! kill -0 "$daemon" 2>/dev/null; then
    fail_service exit 1
  fi
  if out="$(run_as_pg psql -X -h 127.0.0.1 -p "$PGPORT" -U "$PGUSER" -d postgres -tAc 'SELECT 1' 2>/dev/null)" && [ "$out" = "1" ]; then
    ready=1
    break
  fi
  attempts=$((attempts + 1))
  sleep 0.2
done

if [ "$ready" -ne 1 ]; then
  fail_service ready 1
fi

log_phase ready 0
printf '\n::service-ready::\n'
pkill -9 postgres || kill -9 "$daemon"

set +e
wait "$daemon"
rc=$?
set -e
fail_service exit "$rc"
