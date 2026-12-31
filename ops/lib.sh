# Source this in every shell and script, from the project folder. No "set -e" here: it would end your shell at the first command that is meant to fail.
cd "$(dirname "${BASH_SOURCE[0]:-$0}")/.." || return 1            # works in bash and in zsh
export PATH="$HOME/.fly/bin:$PATH" COPYFILE_DISABLE=1              # the second keeps a Mac from packing extra files
[ -f ops/local.env ] && source ops/local.env
on()    { local s=$1; shift; fly sprites exec -o "$ORG" -s "$s" --no-stdin --no-port-forward -- "$@"; }
send()  { local s=$1; shift; tar -czf - --exclude=__pycache__ --exclude=local.env "$@" |
          fly sprites exec -o "$ORG" -s "$s" --no-port-forward --stdin -- sh -c 'mkdir -p /home/sprite/rd && chmod 700 /home/sprite/rd && tar xzf - -C /home/sprite/rd'; }
agent() { on drill-agent sh -c "cd /home/sprite/rd && exec python3 -m $*"; }
app()   { on demo-app    sh -c "cd /home/sprite/rd && exec python3 -m $*"; }
bench() { on drill-bench curl -sS "http://127.0.0.1:8090$1"; }
update_bench() {                   # back to clean, send the code, save a new clean copy, start from it
  local v; v=$(agent common.settings get clean_checkpoint) || return 1
  on drill-bench true || return 1                       # wake it: Fly refuses to restore a sleeping Sprite
  if [ -n "$v" ]; then fly sprites restore -o "$ORG" -s drill-bench --yes "$v" || return 1; fi
  on drill-bench test ! -e /home/sprite/rd-dirty || { echo "STOP: the bench is dirty, so it can't be saved as clean"; return 1; }
  send drill-bench common bench ops && on drill-bench sudo systemctl stop postgresql && on drill-bench sync || return 1
  v=$(fly sprites checkpoint create -o "$ORG" -s drill-bench --comment clean --json |
      python3 -c 'import json,sys; print(json.load(sys.stdin)["checkpoint"])') || return 1
  agent common.settings set clean_checkpoint "$v" && fly sprites restore -o "$ORG" -s drill-bench --yes "$v"
}
save() {                           # save "message": stage everything, stop if a private name is in it, then commit and push
  local name found
  [ -n "${1:-}" ] && [ -n "$ORG" ] && [ "$ORG" != personal ] && [ -n "$MODEL" ] || { echo "STOP: needs a message, and the real ORG and MODEL in ops/local.env"; return 1; }
  git add -A || return 1
  for name in "$ORG" "$MODEL"; do
    found=0; git grep --cached -niF -e "$name" || found=$?          # 1 means nothing found
    [ "$found" -eq 1 ] || { echo "STOP: a private name is in the files above, or the search failed. Nothing was committed or pushed"; return 1; }
  done
  git diff --cached --quiet || git commit -q -m "$1" || return 1
  git push -u origin main
}
