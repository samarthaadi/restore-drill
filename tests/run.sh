#!/usr/bin/env bash
# tests/run.sh [test names]: every test (or the ones named), against a throwaway Postgres 17 that is removed afterwards.
# Uses the Memos in .tools/. As root, Postgres runs as the user postgres, because initdb refuses root.
set -euo pipefail
cd "$(dirname "$0")/.."

stop() { echo "STOP: $*" >&2; exit 1; }

bin=
for d in "${RD_TEST_PG_BIN:-}" /usr/lib/postgresql/17/bin /opt/homebrew/opt/postgresql@17/bin /usr/local/opt/postgresql@17/bin; do
  if [ -n "$d" ] && [ -x "$d/initdb" ] && "$d/postgres" --version | grep -q ' 17\.'; then bin=$d; break; fi
done
[ -n "$bin" ] || stop "Postgres 17 was not found"
py=
for p in python3.14 python3.13 python3.12 python3.11 python3; do
  if command -v "$p" > /dev/null && "$p" -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then py=$p; break; fi
done
[ -n "$py" ] || stop "Python 3.11 or later was not found"
memos=$PWD/.tools/memos
[ -x "$memos" ] && "$memos" --version | grep -q '^26\.11\.3' || stop "Memos 26.11.3 is not in .tools/"

tmp=$(mktemp -d)
as_pg() { if [ "$(id -u)" = 0 ]; then runuser -u postgres -- "$@"; else "$@"; fi; }
[ "$(id -u)" = 0 ] && chown postgres "$tmp"
cleanup() { as_pg "$bin/pg_ctl" -D "$tmp/data" -m immediate stop > /dev/null 2>&1 || true; rm -rf "$tmp"; }
trap cleanup EXIT
as_pg "$bin/initdb" -D "$tmp/data" -U postgres --auth=trust --encoding=UTF8 --locale=C > "$tmp/initdb.log" ||
  { cat "$tmp/initdb.log"; stop "initdb failed"; }
# Only a socket in our own folder: no port is opened, and nothing clashes with another Postgres.
as_pg "$bin/pg_ctl" -D "$tmp/data" -l "$tmp/postgres.log" -w -o "-k $tmp -c listen_addresses= -c fsync=off" start > /dev/null ||
  { cat "$tmp/postgres.log"; stop "Postgres did not start"; }

export PGHOST=$tmp PGPORT=5432 RD_TEST_PG_BIN=$bin RD_TEST_MEMOS=$memos
"$bin/psql" -X -q -U postgres -d postgres -c 'CREATE ROLE memos LOGIN'
if [ $# -gt 0 ]; then "$py" -m unittest "$@"; else "$py" -m unittest discover -s tests; fi    # tests/run.sh tests.test_box
