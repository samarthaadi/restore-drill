#!/usr/bin/env bash
# Creates the three Sprites, their spend limits and the grants. Skips what already exists, so it is safe to run again.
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

make_sprite drill-bench bench
make_sprite drill-agent agent box-ok model-ok
make_sprite demo-app demo box-ok
make_grant agent-calls-bench   bench          agent bench "The agent sends backups to the bench"
make_grant agent-resets-bench  sprite.restore agent bench "The agent wipes the bench"
make_grant agent-calls-restore restore        agent demo  "The agent asks the app to restore"
