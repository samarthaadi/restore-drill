#!/usr/bin/env bash
# tests/run.sh [test names]: every test (or the ones named), against a throwaway Postgres 17 that is removed afterwards.
# Without names, ruff first looks for plain mistakes (its first run downloads it), then every module runs on its own, six at a time, each with its own Postgres.
# Uses the Memos in .tools/ and Chrome (RD_TEST_CHROME, else the usual places). As root, Postgres runs as the user
# postgres, because initdb refuses root.
set -euo pipefail
cd "$(dirname "$0")/.."

stop() { echo "STOP: $*" >&2; exit 1; }

if [ $# = 0 ]; then
  command -v uvx > /dev/null || stop "uvx was not found: install uv"
  # undefined names, unused imports, broken syntax and the like; no style rules
  uvx ruff@0.17.8 check --quiet --no-cache --isolated --target-version py311 --select F,E9,PLE,B006,B008 . ||
    stop "ruff found a mistake, or could not run"
  out=$(mktemp -d); trap 'rm -rf "$out"' EXIT
  modules=$(ls -S tests/test_*.py | xargs -n 1 basename -s .py)          # the longest first: they take the most time
  # .ok is made only after a pass, so a module that was killed or never ran counts as failed
  xargs -P 6 -I{} sh -c 'tests/run.sh tests.{} > "$0/{}" 2>&1 && touch "$0/{}.ok"' "$out" <<< "$modules" || true
  failed=
  for m in $modules; do
    if [ -e "$out/$m.ok" ]; then echo "ok        $m: $(grep '^Ran ' "$out/$m")"
    else failed="$failed $m"; echo "FAILED    $m"; cat "$out/$m" || true; fi
  done
  [ -z "$failed" ] || stop "failed:$failed"
  exit 0
fi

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
chrome=
for c in "${RD_TEST_CHROME:-}" "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" \
         "/Applications/Chromium.app/Contents/MacOS/Chromium" /usr/bin/google-chrome /usr/bin/google-chrome-stable \
         /usr/bin/chromium /usr/bin/chromium-browser; do
  if [ -n "$c" ] && [ -f "$c" ] && [ -x "$c" ]; then chrome=$c; break; fi
done
[ -n "$chrome" ] || stop "Chrome was not found"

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

export PGHOST=$tmp PGPORT=5432 RD_TEST_PG_BIN=$bin RD_TEST_MEMOS=$memos RD_TEST_CHROME=$chrome
"$bin/psql" -X -q -U postgres -d postgres -c 'CREATE ROLE memos LOGIN'
"$py" -m unittest "$@"                  # tests/run.sh tests.test_box
