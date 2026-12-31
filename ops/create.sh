#!/usr/bin/env bash
# Creates the three Sprites, their spend limits and the grants; with "schedules", the three schedules instead.
# Skips what already exists, so it is safe to run again.
set -euo pipefail
source "$(dirname "$0")/lib.sh"
SPEND_LIMIT=0.30                   # dollars a month for each Sprite; a rerun applies a new value

make_sprite() {                    # make_sprite NAME LABEL...
  local name=$1 label args=(); shift
  for label in "$@"; do args+=(--label "$label"); done
  if fly sprites info -o "$ORG" "$name" > /dev/null 2>&1; then echo "exists: $name"
  else fly sprites create -o "$ORG" "$name" "${args[@]}" --max-cpus 2 --max-ram-gb 2 --skip-console; fi
  fly sprites spend-limit set -o "$ORG" "$name" "$SPEND_LIMIT"
}

make_grant() {                     # make_grant ID SERVICE SOURCE TARGET DESCRIPTION
  if fly sprites grants get -o "$ORG" "$1" --service "$2" > /dev/null 2>&1; then echo "exists: grant $1"
  else fly sprites grants create -o "$ORG" "$1" --service "$2" --source-label "$3" --target-label "$4" --description "$5"; fi
}

make_schedule() {                  # make_schedule SPRITE NAME CRON TIMEOUT COMMAND: made paused; run it once, then resume it
  if fly sprites automations get -o "$ORG" "$1" "$2" --json > /dev/null 2>&1; then echo "exists: schedule $2 on $1"
  else fly sprites automations create -o "$ORG" "$1" "$2" --cron "$3" --timezone "$TZ_NAME" --exec --after sleep_if_woken \
         --timeout "$4" --paused -- /bin/sh -c "$5"; fi
}

if [ "${1:-}" = schedules ]; then  # create.sh schedules: only the three schedules
  [ -n "${TZ_NAME:-}" ] || { echo "STOP: TZ_NAME must be in ops/local.env" >&2; exit 1; }
  # The drill and the page work out the nights in config.json's zone: the schedules must use the same one.
  zone=$(agent common.settings get timezone | tr -d '[:space:]') ||
    { echo "STOP: config.json's timezone on drill-agent could not be read. Nothing was created" >&2; exit 1; }
  [ "${zone:-UTC}" = "$TZ_NAME" ] || { echo "STOP: config.json says ${zone:-UTC} (unset means UTC), ops/local.env says" \
    "$TZ_NAME. Nothing was created. To use $TZ_NAME: source ops/lib.sh; agent common.settings set timezone $TZ_NAME" >&2
    exit 1; }
  make_schedule demo-app backup '0 2 * * *' 30m \
    'cd /home/sprite/rd && exec python3 -m app.backup >> /home/sprite/backup.log 2>&1'
  make_schedule drill-agent nightly '0 5 * * *' 55m \
    'cd /home/sprite/rd && exec python3 -m agent.night --kind nightly >> /home/sprite/rd-data/night.log 2>&1'
  make_schedule drill-agent second-chance '7 6 * * *' 55m \
    'cd /home/sprite/rd && exec python3 -m agent.night --kind second_chance >> /home/sprite/rd-data/night.log 2>&1'
  exit 0
fi

make_sprite drill-bench bench
make_sprite drill-agent agent box-ok model-ok
make_sprite demo-app demo box-ok
make_grant agent-calls-bench   bench          agent bench "The agent sends backups to the bench"
make_grant agent-resets-bench  sprite.restore agent bench "The agent wipes the bench"
make_grant agent-calls-restore restore        agent demo  "The agent asks the app to restore"
