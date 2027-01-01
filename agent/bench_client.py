"""The agent's side of the bench: wake it, wipe it and prove both the wipe and that it is offline."""
import argparse
import hashlib
import http.client
import json
import os
import re
import subprocess
import sys
import time
import urllib.request

from agent import ledger
from common import settings
from common.recipe import DEFAULT as DEFAULT_RECIPE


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
    problem = wipe_and_isolate(attempt, checkpoint, pretend)
    if problem:
        run["reason"] = problem
        return 1
    run["verdict"], run["reason"] = None, "ok"      # a wipe check proves the bench, it has no backup verdict
    return 0


def wipe_and_isolate(attempt, checkpoint, pretend=None):
    """Wipes the bench and checks that it is offline, writing both into ATTEMPT. None if both are proven,
    else the reason: wipe_not_proven or bench_not_isolated."""
    try:
        attempt["wipe"], answer = _wipe(checkpoint, pretend)
    except WipeNotProven as e:
        print(f"NOT PROVEN  {e}")
        return "wipe_not_proven"
    # Judged from the same answer that proved the wipe, so nothing can change in between.
    internet, links = answer.get("internet"), answer.get("connections")
    if pretend == "bench_open":
        print("pretend     the test machine is taken as online, on purpose (planted)")
        internet = "open"
    if internet in ("blocked", "open") and type(links) is int:
        attempt["isolation"] = {"internet": internet, "connections": links}
    isolated = internet == "blocked" and links == 0 and type(links) is int
    print(f"{'isolated' if isolated else 'NOT ISOLATED':<12}internet {internet}, connections {links}")
    return None if isolated else "bench_not_isolated"


class BenchError(Exception):
    """The bench didn't take the files, or gave no result."""


def _ask(method, path, body=None, headers=None, timeout=None):
    """(status, body), also for error answers. BenchError if there is no answer."""
    request = urllib.request.Request(settings.BENCH_URL + path, data=body, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(request, timeout=timeout or settings.HTTP_TIMEOUT_S) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        with e:
            return e.code, e.read()
    except NO_ANSWER as e:
        raise BenchError(f"{method} {path}: no answer ({e})")


def send_files(folder, manifest):
    """Sends the three files. The bench keeps each only if it matches the manifest's SHA-256."""
    for name, part in (("memos.dump", "dump"), ("files.tar.gz", "files"), ("manifest.json", None)):
        with open(os.path.join(folder, name), "rb") as f:
            data = f.read()
        sha256 = manifest[part]["sha256"] if part else hashlib.sha256(data).hexdigest()
        status, _ = _ask("PUT", f"/files/{name}", data, {"X-Sha256": sha256}, settings.SEND_TIMEOUT_S)
        if status != 201:
            raise BenchError(f"the bench refused {name}: {status}")


def readable(answer):
    """True if a finished attempt has the shape the drill reads: checks with an id and a status, timings,
    and a profile (or none)."""
    checks, timings, profile = answer.get("checks", []), answer.get("timings", {}), answer.get("profile")
    return (isinstance(checks, list)
            and all(isinstance(c, dict) and isinstance(c.get("id"), str) and isinstance(c.get("status"), str)
                    for c in checks)
            and isinstance(timings, dict)
            and (profile is None or (isinstance(profile, dict) and isinstance(profile.get("tables", {}), dict)
                                     and isinstance(profile.get("facts"), (dict, type(None))))))


def attempt(recipe=None, keep_open=False):
    """Starts an attempt with RECIPE (the default if None) and waits for its answer."""
    body = json.dumps({"recipe": recipe or DEFAULT_RECIPE, "keep_open": keep_open}).encode()
    status, body = _ask("POST", "/attempts", body, {"Content-Type": "application/json"})
    if status != 202:
        raise BenchError(f"the attempt could not start: {status}")
    try:
        attempt_id = json.loads(body)["attempt_id"]
    except (ValueError, TypeError, KeyError):
        attempt_id = None
    if not (isinstance(attempt_id, str) and re.match(r"^a\d+$", attempt_id)):
        raise BenchError("the bench's answer to a new attempt could not be read")
    deadline = time.monotonic() + settings.ATTEMPT_PATIENCE_S
    while time.monotonic() < deadline:
        try:
            status, body = _ask("GET", f"/attempts/{attempt_id}")
            answer = json.loads(body) if status == 200 else None
        except (BenchError, ValueError):
            answer = None                         # a short break doesn't end the attempt
        if isinstance(answer, dict) and answer.get("state") in ("done", "error"):
            if not readable(answer):
                raise BenchError("the bench's result could not be read")
            return answer
        time.sleep(settings.POLL_S)
    raise BenchError(f"the attempt gave no result in {settings.ATTEMPT_PATIENCE_S:g} s")


def main(argv):
    parser = argparse.ArgumentParser(prog="agent.bench_client")
    parser.add_argument("command", choices=["prove"])
    parser.add_argument("--pretend", choices=["no_wipe"], help="skip the restore, to check that it is caught")
    args = parser.parse_args(argv)
    with settings.Awake():
        try:
            with ledger.lock():                    # never two wipes at once, nor a wipe during a drill
                return prove(args.pretend)
        except ledger.Locked as e:
            print(f"STOP: {e}. Nothing was done.")
            return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

