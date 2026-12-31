#!/usr/bin/env bash
# install.sh app|bench: Postgres 17 and Memos 26.11.3 on this Sprite. Runs on the Sprite as "sprite", with sudo.
# Safe to run again: it changes only what differs, and restarts Postgres only if its settings changed.
set -euo pipefail

MODE=${1:-}
PG=/usr/lib/postgresql/17/bin
ETC=/etc/postgresql/17/main
MEMOS_URL=https://github.com/usememos/memos/releases/download/26.11.3/memos_26.11.3_linux_amd64.tar.gz
MEMOS_SHA256=971f68a2ecd5ab97a42d058deec8b2e91a52eb43de7d3128b16b7b04fa5b5590
MEMOS_ARCHIVE=/var/cache/restore-drill/memos_26.11.3_linux_amd64.tar.gz

stop() { echo "STOP: $*" >&2; exit 1; }
[ "$MODE" = app ] || [ "$MODE" = bench ] || stop "usage: install.sh app|bench"
[ "$(id -un)" = sprite ] || stop "run this as the user sprite, not $(id -un)"
arch=$(dpkg --print-architecture)
[ "$arch" = amd64 ] || stop "the Memos checksum is for linux amd64, and this machine is $arch"
cd /                               # so that commands run as other users don't complain about this folder

put() {                            # put FILE TEXT: write FILE only if it differs, and remember the change
  if [ "$(sudo cat "$1" 2> /dev/null)" != "$2" ]; then printf '%s\n' "$2" | sudo tee "$1" > /dev/null; changed=1; fi
}
sql() { "$PG/psql" -X -q -v ON_ERROR_STOP=1 -U postgres -d postgres; }

# Must exist before the cluster is created, or the database can end up in SQL_ASCII.
sudo mkdir -p /etc/postgresql-common/createcluster.d
put /etc/postgresql-common/createcluster.d/drill.conf "initdb_options = '--encoding=UTF8 --locale=C.UTF-8 --data-checksums'"

if ! dpkg -s postgresql-17 > /dev/null 2>&1; then
  sudo apt-get update -q
  sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -q postgresql-common ca-certificates curl
  sudo /usr/share/postgresql-common/pgdg/apt.postgresql.org.sh -y
  sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -q postgresql-17
fi
[ -d "$ETC" ] || stop "postgresql-17 is installed, but there is no cluster in $ETC"

changed=0
put "$ETC/conf.d/drill.conf" "port = 5432
listen_addresses = '127.0.0.1'
timezone = 'UTC'
log_timezone = 'UTC'"
put "$ETC/pg_hba.conf" "local all all peer map=drill
host all all 127.0.0.1/32 scram-sha-256"
put "$ETC/pg_ident.conf" "drill postgres postgres
drill sprite postgres
drill sprite memos
drill probe probe"
if [ "$changed" = 1 ]; then sudo systemctl restart postgresql; else sudo systemctl start postgresql; fi
for _ in $(seq 30); do "$PG/pg_isready" -q && break; sleep 1; done
"$PG/pg_isready" -q || stop "Postgres 17 did not start"

sql <<'SQL'
SELECT 'CREATE ROLE memos LOGIN' WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'memos') \gexec
SQL
if [ "$MODE" = app ]; then
  sql <<'SQL'
SELECT 'CREATE DATABASE memos OWNER memos TEMPLATE template0 ENCODING ''UTF8'' LOCALE ''C.UTF-8'''
  WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = 'memos') \gexec
SQL
else
  id probe > /dev/null 2>&1 || sudo useradd --system --shell /usr/sbin/nologin probe
  sql <<'SQL'
SELECT 'CREATE ROLE probe LOGIN' WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'probe') \gexec
SQL
  chmod 711 /home/sprite         # so that probe may pass through
fi

# Keep the checked archive, so that a second run needs no internet (the bench loses it).
if ! echo "$MEMOS_SHA256  $MEMOS_ARCHIVE" | sha256sum -c --status - 2> /dev/null; then
  sudo mkdir -p "$(dirname "$MEMOS_ARCHIVE")"
  tmp=$(mktemp)
  curl -fsSL --retry 3 -o "$tmp" "$MEMOS_URL"
  echo "$MEMOS_SHA256  $tmp" | sha256sum -c --status - || stop "the Memos download does not match its SHA-256"
  sudo mv "$tmp" "$MEMOS_ARCHIVE"
  sudo chmod 644 "$MEMOS_ARCHIVE"
fi
if ! tar -xzOf "$MEMOS_ARCHIVE" memos | cmp -s - /usr/local/bin/memos; then
  tmp=$(mktemp -d)
  tar -xzf "$MEMOS_ARCHIVE" -C "$tmp" memos
  sudo install -m 755 "$tmp/memos" /usr/local/bin/memos
  rm -rf "$tmp"
fi

# The checks. Every sign-in here must work without a password.
failed=0
check() {                          # check WHAT EXPECTED ACTUAL
  if [ "$3" = "$2" ]; then echo "ok      $1: $3"; else echo "FAILED  $1: expected $2, got ${3:-nothing}"; failed=1; fi
}
ask() { env -u PGPASSWORD PGPASSFILE=/nonexistent "$PG/psql" -X -w -At -U "$1" -d "$2" -c "$3" 2>&1 || true; }
check "server version" 17 "$(ask postgres postgres "SELECT current_setting('server_version_num')::int / 10000")"
check "databases not in UTF8" 0 "$(ask postgres postgres "SELECT count(*) FROM pg_database WHERE encoding <> pg_char_to_encoding('UTF8')")"
check "data checksums" on "$(ask postgres postgres 'SHOW data_checksums')"
check "time zone" UTC "$(ask postgres postgres 'SHOW TimeZone')"
check "listen address" 127.0.0.1 "$(ask postgres postgres 'SHOW listen_addresses')"
check "sprite signs in as postgres" postgres "$(ask postgres postgres 'SELECT current_user')"
if [ "$MODE" = app ]; then
  check "sprite signs in as memos to memos" memos "$(ask memos memos 'SELECT current_user')"
else
  check "sprite signs in as memos" memos "$(ask memos postgres 'SELECT current_user')"
  check "probe signs in as probe" probe "$(sudo -u probe env -u PGPASSWORD PGPASSFILE=/nonexistent "$PG/psql" -X -w -At -U probe -d postgres -c 'SELECT current_user' 2>&1 || true)"
fi
check "Memos archive SHA-256" "$MEMOS_SHA256" "$(sha256sum "$MEMOS_ARCHIVE" 2>&1 | cut -d' ' -f1)"
check "Memos in /usr/local/bin is the checked one" yes "$(tar -xzOf "$MEMOS_ARCHIVE" memos | cmp -s - /usr/local/bin/memos && echo yes)"

[ "$failed" = 0 ] || stop "install.sh $MODE did not pass its checks"
echo "install.sh $MODE: all checks passed"
