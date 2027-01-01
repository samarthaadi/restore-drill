#!/usr/bin/env bash
# ops/deploy.sh all|agent|bench|app|check: the tests, then the code and the services, then the check from outside.
# Refuses near a scheduled run and while a drill holds its lock. Never installs packages: the bench has no internet.
# DEPLOY_NOW (an ISO time) stands in for the clock, for tests only.
set -euo pipefail
source "$(dirname "$0")/lib.sh"

stop() { echo "STOP: $*" >&2; exit 1; }
what=${1:-}
case "$what" in all|agent|bench|app|check) ;; *) stop "usage: ops/deploy.sh all|agent|bench|app|check" ;; esac
[ -n "${ORG:-}" ] && [ "$ORG" != personal ] || stop "the real ORG must be in ops/local.env"
py=
for p in python3.14 python3.13 python3.12 python3.11 python3; do
  if command -v "$p" > /dev/null && "$p" -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then py=$p; break; fi
done
[ -n "$py" ] || stop "Python 3.11 or later was not found"

check() {                          # the public page and its JSON, signed out: nothing private may be in them
  local url path out body word name bad=0
  url=$(fly sprites url -o "$ORG" drill-agent 2> /dev/null | grep -Eo 'https?://[^[:space:]]+' | head -n 1) || true
  [ -n "$url" ] || stop "the public address of drill-agent could not be found"
  for path in / /api/state; do
    # Nothing from curl itself: its errors show the address, which can hold the organization's name.
    out=$(curl -s -m 30 -w '\n%{http_code}' "${url%/}$path" 2> /dev/null) || out=$'\n000'
    body=${out%$'\n'*}
    if [ "${out##*$'\n'}" != 200 ]; then echo "FAILED  $path did not answer 200"; bad=1; continue; fi
    if grep -qiF -e "$ORG" <<< "$body"; then echo "FAILED  $path holds the organization's name"; bad=1; fi
    if [ -n "${MODEL:-}" ] && grep -qiF -e "$MODEL" <<< "$body"; then echo "FAILED  $path holds the model's name"; bad=1; fi
    for word in conn_ sprite.internal heliotrope-ledger; do
      if grep -qiF -e "$word" <<< "$body"; then echo "FAILED  $path holds $word"; bad=1; fi
    done
    if grep -qiE '[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}' <<< "$body"; then echo "FAILED  $path holds an email address"; bad=1; fi
  done
  out=$(curl -s -o /dev/null -m 30 -w '%{http_code} %{content_type}' "${url%/}/preview.png" 2> /dev/null) || out=000
  if [ "$out" != "200 image/png" ]; then echo "FAILED  /preview.png did not answer 200 as image/png"; bad=1; fi
  for name in owner restore; do    # both stay behind Fly's sign-in: a stranger gets 401, and nothing else will do
    if [ "$name" = owner ]; then url=${DEPLOY_OWNER_URL:-https://owner--drill-agent--default--$ORG.sprites.app/}
    else url=${DEPLOY_RESTORE_URL:-https://restore--demo-app--default--$ORG.sprites.app/health}; fi
    out=$(curl -s -o /dev/null -m 30 -w '%{http_code}' -H 'Accept: application/json' "$url" 2> /dev/null) || out=000
    if [ "$out" != 401 ]; then echo "FAILED  the $name address answered $out to a signed-out visitor, not 401"; bad=1; fi
  done
  [ "$bad" = 0 ] || stop "the public page shows something it must not, or a private one is open"
  echo "check     /, /api/state and /preview.png, signed out: nothing private; owner and restore refuse a stranger"
}

refuse_near_run() {                # the schedules run at 02:00, 05:00 and 06:07 in config.json's zone
  local when
  when=$("$py" - "$zone" "${DEPLOY_NOW:-}" <<'EOF'
import datetime, sys, zoneinfo
zone = zoneinfo.ZoneInfo(sys.argv[1] or "UTC")
now = datetime.datetime.fromisoformat(sys.argv[2]) if sys.argv[2] else datetime.datetime.now(datetime.timezone.utc)
clock = now.astimezone(zone).strftime("%H:%M")
print("near" if "01:45" <= clock <= "02:30" or "04:45" <= clock <= "06:45" else "clear")
EOF
  ) || stop "the time in config.json's zone could not be worked out. Nothing was sent"
  [ "$when" = clear ] || stop "a scheduled run is near: no deploys from 01:45 to 02:30 or 04:45 to 06:45 (${zone:-UTC}). Nothing was sent"
}

deploy_agent() {
  send drill-agent common agent web ops
  if [ -n "${MODEL:-}" ]; then agent common.settings set model "$MODEL"; fi        # a blank one leaves what is there
  if [ -n "${MODEL_USD_IN:-}" ]; then agent common.settings set usd_in "$MODEL_USD_IN"; fi
  if [ -n "${MODEL_USD_OUT:-}" ]; then agent common.settings set usd_out "$MODEL_USD_OUT"; fi
  fly sprites services restart -o "$ORG" drill-agent http
  fly sprites services restart -o "$ORG" drill-agent owner
  echo "agent     code sent, config.json written, both pages restarted"
}

deploy_app() {
  send demo-app common app ops
  # Under the lock, so no backup or restore starts before both run the new code. restore last: its repair of a
  # half-done swap waits for the lock, so it starts once this is done.
  on demo-app flock -w 3600 /home/sprite/rd-app.lock sh -c \
    '/.sprite/bin/sprite-env services restart http && /.sprite/bin/sprite-env services restart restore' ||
    stop "the restarts on demo-app failed, or a backup or a restore held its lock. The code was sent; run it again"
  # sprite-env services always exits 0: only an answer shows that they run again
  on demo-app timeout 60 sh -c 'until curl -fso /dev/null -m 2 http://127.0.0.1:8080/healthz &&
    curl -fso /dev/null -m 2 http://127.0.0.1:8090/health; do sleep 1; done' ||
    stop "Memos or the restore service on demo-app did not answer within 60 seconds of the restart"
  echo "app       code sent, Memos and the restore service restarted and answering"
}

fingerprint() {                    # every file that may be sent, as it is now
  "$py" - <<'EOF'
import hashlib, os
h = hashlib.sha256()
for top in ("common", "agent", "web", "app", "bench", "ops"):
    for folder, dirs, files in os.walk(top):
        dirs[:] = sorted(d for d in dirs if d != "__pycache__")
        for name in sorted(f for f in files if f != "local.env"):
            path = os.path.join(folder, name)
            with open(path, "rb") as f:
                h.update(path.encode() + b"\0" + hashlib.sha256(f.read()).digest())
print(h.hexdigest())
EOF
}

if [ "$what" = check ]; then check; exit 0; fi
tested=$(fingerprint) || stop "the files to send could not be read"
echo "tests     tests/run.sh"
tests/run.sh || stop "a test failed. Nothing was sent"
zone=$(agent common.settings get timezone | tr -d '[:space:]') || stop "config.json on drill-agent could not be read. Nothing was sent"
refuse_near_run
echo "lock      waiting until no drill runs on drill-agent"
on drill-agent flock -w 3600 /home/sprite/rd-data/drill.lock true || stop "a drill still holds its lock. Nothing was sent"
if [ "$what" = all ] || [ "$what" = app ]; then     # a restart in a restore or a backup would cut it short
  echo "lock      waiting until no backup or restore runs on demo-app"
  on demo-app flock -w 3600 /home/sprite/rd-app.lock true ||
    stop "a backup or a restore still holds the lock on demo-app. Nothing was sent"
fi
refuse_near_run                    # the wait may have run into a window
[ "$(fingerprint)" = "$tested" ] || stop "files changed since the tests ran. Nothing was sent; run it again"
case "$what" in
  all)   deploy_agent; deploy_app; update_bench; echo "bench     new clean copy saved and started" ;;
  agent) deploy_agent ;;
  app)   deploy_app ;;
  bench) update_bench; echo "bench     new clean copy saved and started" ;;
esac
check
