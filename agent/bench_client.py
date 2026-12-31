"""The agent's side of the bench: wake it, wipe it and prove both the wipe and that it is offline."""
import argparse
import http.client
import json
import subprocess
import sys
import time
import urllib.request

from agent import ledger
from common import settings


class WipeNotProven(Exception):
    pass


# What a bench that is asleep, restarting or cut off can give instead of an answer.
NO_ANSWER = (OSError, ValueError, http.client.HTTPException)


def _call(method, path):
    request = urllib.request.Request(settings.BENCH_URL + path, method=method)
    with urllib.request.urlopen(request, timeout=settings.HTTP_TIMEOUT_S) as r:
        return r.status, r.read()


HEALTH_FIELDS = ("instance", "dirty", "leftovers", "postgres", "internet", "connections")


def _health():
    """The bench's /health answer. An answer of another shape counts as no answer."""
    answer = json.loads(_call("GET", "/health")[1])
    if not isinstance(answer, dict) or not all(field in answer for field in HEALTH_FIELDS):
        raise ValueError("an answer of the wrong shape")
    return answer


def wake():
    """The bench's /health answer. It may be asleep, so keep asking, each try short."""
    deadline = time.monotonic() + settings.WAKE_PATIENCE_S
    while True:
        try:
            return _health()
        except NO_ANSWER as e:
            if time.monotonic() >= deadline:
                raise WipeNotProven(f"the bench did not answer in {settings.WAKE_PATIENCE_S:g} s: {e}")
        time.sleep(settings.POLL_S)


def _missing(answer, old_instance):
    """What this one answer doesn't show yet. Empty means the wipe is proven."""
    missing = []
    if not answer["instance"] or answer["instance"] == old_instance:
        missing.append("a new instance")
    if answer.get("dirty") is not False:
        missing.append("marker gone")
    if type(answer.get("leftovers")) is not int or answer["leftovers"] != 0:     # -1 means it couldn't count
        missing.append("leftovers 0")
    if answer.get("postgres") is not True:
        missing.append("postgres true")
    return ", ".join(missing)


def _restore(checkpoint):
    try:
        done = subprocess.run(settings.SPRITE_ENV + ["sprite", "restore", settings.BENCH_SPRITE, checkpoint],
                              capture_output=True, text=True, timeout=settings.RESTORE_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        raise WipeNotProven(f"the restore took longer than {settings.RESTORE_TIMEOUT_S:g} s")
    except OSError as e:
        raise WipeNotProven(f"the restore could not be run: {e}")
    if done.returncode != 0:
        raise WipeNotProven(f"the restore exited with {done.returncode}: {done.stderr.strip()[-300:]}")


def wipe(checkpoint, pretend=None):
    """Marks the bench, restores the clean checkpoint and proves the marker and everything else are gone.
    pretend="no_wipe" skips only the restore, so the usual checks must catch it."""
    return _wipe(checkpoint, pretend)[0]


def _wipe(checkpoint, pretend):
    """The wipe record, and the /health answer that proved it."""
    before = wake()
    print(f"awake       instance {before['instance']}")
    try:
        status = _call("POST", "/dirty")[0]
    except NO_ANSWER as e:
        raise WipeNotProven(f"the marker could not be set: {e}")
    if status != 204 or wake()["dirty"] is not True:
        raise WipeNotProven("the marker could not be set, so its absence would prove nothing")
    print("marked dirty")
    began = time.monotonic()
    if pretend == "no_wipe":
        print("pretend     the restore is skipped on purpose (planted)")
    else:
        _restore(checkpoint)
    deadline = time.monotonic() + settings.WIPE_PATIENCE_S
    missing = "an answer"
    while True:
        try:
            after = _health()
            missing = _missing(after, before["instance"])
            if not missing:
                break
        except NO_ANSWER:
            pass                                   # normal while the bench restarts
        if time.monotonic() >= deadline:
            raise WipeNotProven(f"after {settings.WIPE_PATIENCE_S:g} s, still missing: {missing}")
        time.sleep(settings.POLL_S)
    seconds = round(time.monotonic() - began, 1)
    print(f"wiped       new instance {after['instance']}, marker gone, leftovers 0, postgres true    {seconds} s")
    return {"new_instance": True, "marker_gone": True, "leftovers": 0, "seconds": seconds}, after


def prove(pretend=None):
    """Wipe plus isolation, saved as a run of kind wipe_check. 0 only if both are proven."""
    checkpoint = settings.load_config().get("clean_checkpoint")
    if not checkpoint:
        print("STOP: clean_checkpoint is not set in config.json. Run update_bench first. Nothing was restored.")
        return 1
    run = ledger.open_run("wipe_check")
    run["planted"] = pretend                       # so the page can say we did it on purpose
    run["verdict"], run["reason"] = "not_tested", "interrupted"     # unless we get further
    try:
        return _check(run, checkpoint, pretend)
    finally:                                       # always finished, so an old success can't stay the newest
        run["state"], run["finished_at"] = "done", ledger.iso(settings.now())
        ledger.save(run)


def _check(run, checkpoint, pretend):
    attempt = {"wipe": None, "isolation": None}
    run["attempts"].append(attempt)
    try:
        attempt["wipe"], answer = _wipe(checkpoint, pretend)
    except WipeNotProven as e:
        print(f"NOT PROVEN  {e}")
        run["reason"] = "wipe_not_proven"
        return 1
    # Judged from the same answer that proved the wipe, so nothing can change in between.
    internet, links = answer.get("internet"), answer.get("connections")
    if internet in ("blocked", "open") and type(links) is int:
        attempt["isolation"] = {"internet": internet, "connections": links}
    isolated = internet == "blocked" and links == 0 and type(links) is int
    print(f"{'isolated' if isolated else 'NOT ISOLATED':<12}internet {internet}, connections {links}")
    if not isolated:
        run["reason"] = "bench_not_isolated"
        return 1
    run["verdict"], run["reason"] = None, "ok"      # a wipe check proves the bench, it has no backup verdict
    return 0


def main(argv):
    parser = argparse.ArgumentParser(prog="agent.bench_client")
    parser.add_argument("command", choices=["prove"])
    parser.add_argument("--pretend", choices=["no_wipe"], help="skip the restore, to check that it is caught")
    args = parser.parse_args(argv)
    with settings.Awake():
        return prove(args.pretend)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
