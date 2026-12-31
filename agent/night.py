"""The drill: python3 -m agent.night --kind manual. Download, prove the wipe and the isolation, restore, check,
decide. Code decides the verdict (agent/verdict.py)."""
import argparse
import datetime
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import time

from agent import bench_client, ledger, verdict
from common import box, settings

HEADLINE_KINDS = ("nightly", "second_chance", "manual")      # the kinds that may be the headline
DISPLAY = [{"id": "arrived", "label": "The backup arrived", "status": "pass", "detail": "", "expected": None,
            "actual": None},
           {"id": "same_file", "label": "It is the same file that was made", "status": "pass", "detail": "",
            "expected": None, "actual": None}]
LOOKS_LIKE = {"id": "looks_like_last_proven", "label": "It looks like the last good backup", "status": "not_checked",
              "detail": "comes in slice 3", "expected": None, "actual": None}
RETRY = ("wipe_not_proven", "check_missing")                   # one more try, then Not tested


def last_proven():
    """Until slice 3: (found, none or unreadable; the newest backup that passed in our own run records)."""
    run = ledger.latest(HEADLINE_KINDS, lambda r: r.get("verdict") == "recoverable")
    if run is None:
        return "none", None
    found = run.get("last_proven")
    try:
        backup_id, taken_at = found["backup_id"], found["taken_at"]
        settings.unstamp(backup_id)
        if not TIME.match(taken_at):
            raise ValueError(taken_at)
        settings.unstamp(taken_at.replace(":", ""))
    except (KeyError, TypeError, ValueError):
        print(f"last good backup: the record of run {run.get('run_id')} can't be read")
        return "unreadable", None
    return "found", {"backup_id": backup_id, "taken_at": taken_at}


def drill(run, pretend=None):
    """Fills RUN as the drill goes. The verdict is set at every stop, so a missing result is never a pass."""
    night = {"interrupted": False, "box": None, "last_proven": None, "arrival": None, "download": None,
             "bench": None, "checks": [], "photo_list": False, "last_proven_fails_too": False,
             "replay_unfinished": False}

    def stop():
        run["verdict"], run["reason"] = verdict.decide(night)

    night["last_proven"], proven = last_proven()
    run["last_proven"] = {**proven, "tried_tonight": False} if proven else \
        {"unreadable": True} if night["last_proven"] == "unreadable" else None    # never "none proven" for it
    run["stage"] = "box"
    folders = _backups(night, pretend)
    if folders is None or night["last_proven"] == "unreadable":
        return stop()
    finished = [f for f in folders if f.finished]
    print(f"box       {len(finished)} finished backup{'s' if len(finished) != 1 else ''}"
          + (f", newest {finished[0].backup_id}" if finished else ""))
    later = datetime.timedelta(days=3 if pretend == "no_backup" else 0)      # pretend that today is 3 days on
    if pretend == "no_backup":
        print("pretend   today is taken as three days later, on purpose (planted)")
    night["arrival"], backup = verdict.arrived(folders, settings.now() + later)
    if not backup:                             # a backup that finishes a few minutes late still counts
        print(f"arrived   {night['arrival']} since {ledger.iso(verdict.due(settings.now() + later))}; "
              f"looking again in {settings.LATE_BACKUP_S:g} s")
        time.sleep(settings.LATE_BACKUP_S)
        folders = _backups(night, pretend)
        if folders is None:
            return stop()
        night["arrival"], backup = verdict.arrived(folders, settings.now() + later)
        if not backup:
            print(f"arrived   {night['arrival']}, also {settings.LATE_BACKUP_S:g} s later")
            return stop()
    run["backup_id"] = backup.backup_id
    run["later_unfinished"] = [f.backup_id for f in folders if not f.finished and f.backup_id > backup.backup_id]
    run["stage"] = "download"
    work = tempfile.mkdtemp(dir=_work_folder())
    try:
        began = time.monotonic()
        night["download"], manifest = download(backup, work, night)
        download_s = round(time.monotonic() - began, 1)
        if night["download"] != "ok":
            return stop()
        print("download  3 files, SHA-1 and SHA-256 match")
        run["stage"] = "bench"
        for _ in range(2):
            night["bench"], night["checks"] = try_backup(run, backup, manifest, work, pretend)
            stop()
            if run["reason"] not in RETRY:
                break
        attempt = run["attempts"][-1]
        attempt["timings"]["download_s"] = download_s
        if run["verdict"] == "recoverable":
            run["last_proven"] = {"backup_id": backup.backup_id, "taken_at": manifest["taken_at"], "tried_tonight": True}
            run["recover_seconds"] = round(sum(attempt["timings"].get(k, 0) for k in
                                               ("download_s", "restore_db_s", "unpack_files_s", "checks_s")), 1)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _backups(night, pretend):
    """Box's backup folders, or None if Box can't be read; night["box"] says which."""
    if pretend == "box_down":
        print("pretend   Box is taken as down, on purpose (planted)")
        night["box"] = "unavailable"
        return None
    try:
        folders = box.backups()
    except box.BoxSignin as e:
        night["box"] = "signin"
        print(f"box       refused: {e}")
        return None
    except box.BoxError as e:
        night["box"] = "unavailable"
        print(f"box       not reached: {e}")
        return None
    night["box"] = "ok"
    return folders


def _work_folder():
    folder = os.path.join(settings.BASE, "work")
    os.makedirs(folder, exist_ok=True)
    return folder


def download(backup, work, night):
    """(ok, manifest) or (the problem, None): transfer_failed, incomplete or checksum_differs. Box's own SHA-1
    first, then the manifest's SHA-256. Only the three names we know are ever written."""
    try:
        manifest = json.loads(_fetch(backup, "manifest.json", work))
    except box.TransferFailed:
        return "transfer_failed", None
    except (KeyError, ValueError):               # no manifest, or one that isn't JSON
        print("download  the manifest can't be read")
        return "incomplete", None
    except box.BoxError as e:
        night["box"] = "signin" if isinstance(e, box.BoxSignin) else "unavailable"
        return "transfer_failed", None
    if not readable(manifest, backup.backup_id):
        print("download  the manifest can't be read")
        return "incomplete", None
    for name, part in (("memos.dump", "dump"), ("files.tar.gz", "files")):
        try:
            data = _fetch(backup, name, work)
        except KeyError:
            print(f"download  {name} is missing")
            return "incomplete", None
        except box.TransferFailed:
            print(f"download  {name} did not match Box's SHA-1, twice")
            return "transfer_failed", None
        except box.BoxError as e:
            night["box"] = "signin" if isinstance(e, box.BoxSignin) else "unavailable"
            return "transfer_failed", None
        if len(data) != manifest[part]["bytes"] or hashlib.sha256(data).hexdigest() != manifest[part]["sha256"]:
            print(f"download  {name} matches Box, but not the manifest's SHA-256")
            return "checksum_differs", None
    return "ok", manifest


def _fetch(backup, name, work):
    entry = backup.files[name]                      # KeyError: the folder doesn't have it
    file_id, size, sha1 = entry.get("id"), entry.get("size"), entry.get("sha1")
    if not (isinstance(file_id, str) and file_id and type(size) is int and size >= 0
            and isinstance(sha1, str) and re.match(r"^[0-9a-f]{40}$", sha1)):
        raise box.BoxError(f"Box's entry for {name} could not be read")       # Box's answer, not the backup
    data = box.download(file_id, size, sha1)
    with open(os.path.join(work, name), "wb") as f:
        f.write(data)
    return data


SHA256 = re.compile(r"^[0-9a-f]{64}$")
TIME = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")


def readable(manifest, backup_id):
    """True if the manifest has every part the drill needs, in the right shape, and names our two files."""
    try:
        if not TIME.match(manifest["taken_at"]):
            return False
        settings.unstamp(manifest["taken_at"].replace(":", ""))         # a real date and time
        return (manifest["format"] == 1 and manifest["backup_id"] == backup_id
                and manifest["dump"]["name"] == "memos.dump" and manifest["files"]["name"] == "files.tar.gz"
                and all(type(manifest[p]["bytes"]) is int and SHA256.match(str(manifest[p]["sha256"]))
                        for p in ("dump", "files"))
                and _counts(manifest["tables"]) and isinstance(manifest["facts"], dict))
    except (KeyError, TypeError, AttributeError, ValueError):
        return False


def _counts(tables):
    """True for a non-empty list of tables, each with a whole, non-negative number of rows."""
    return (isinstance(tables, dict) and bool(tables)
            and all(isinstance(t, dict) and type(t.get("rows")) is int and t["rows"] >= 0 for t in tables.values()))


def try_backup(run, backup, manifest, work, pretend=None):
    """One try on a freshly wiped bench: (bench outcome, checks)."""
    attempt = {"backup_id": backup.backup_id, "recipe_origin": "default", "wipe": None, "isolation": None,
               "checks": [], "timings": {}}
    run["attempts"].append(attempt)
    checkpoint = settings.load_config().get("clean_checkpoint")
    if not checkpoint:
        print("STOP: clean_checkpoint is not set in config.json. Run update_bench first.")
        return "wipe_not_proven", []
    problem = bench_client.wipe_and_isolate(attempt, checkpoint, pretend)
    if problem:
        return {"wipe_not_proven": "wipe_not_proven", "bench_not_isolated": "not_isolated"}[problem], []
    try:
        bench_client.send_files(work, manifest)
        answer = bench_client.attempt()
    except bench_client.BenchError as e:
        print(f"restore   no result: {e}")
        return "ok", []                            # the wipe was proven; the checks are missing
    checks = answer.get("checks") if isinstance(answer.get("checks"), list) else []
    attempt["checks"] = DISPLAY + checks + [LOOKS_LIKE]
    attempt["timings"] = {k: v for k, v in (answer.get("timings") or {}).items() if type(v) in (int, float)}
    profile = answer.get("profile") if isinstance(answer.get("profile"), dict) else {}
    attempt["facts"] = {"expected": manifest["facts"], "restored": profile.get("facts")}
    statuses = {c.get("id"): c for c in checks if isinstance(c, dict)}
    restores, counts = statuses.get("restores", {}), statuses.get("counts", {})
    print(f"restore   {'ok' if restores.get('status') == 'pass' else restores.get('status')}"
          f"    counts  {counts.get('detail') or counts.get('status')}    photos  not checked")
    return "ok", attempt["checks"]


def already_done(kind):
    """True for the 06:07 run if tonight's scheduled drill already has a verdict other than Not tested."""
    return kind == "second_chance" and ledger.done_tonight(settings.now())


def _arguments(argv):
    parser = argparse.ArgumentParser(prog="agent.night")
    parser.add_argument("--kind", required=True, choices=[k for k in ledger.KINDS if k != "wipe_check"])
    parser.add_argument("--pretend", choices=["box_down", "no_backup", "bench_open"],
                        help="rehearse a bad night, labelled as planted; nothing is written to Box")
    parser.add_argument("--pause", type=int, metavar="SECONDS", help="rehearsals only: wait this long first, held awake")
    args = parser.parse_args(argv)
    if args.pretend and args.kind in ledger.SCHEDULED:
        parser.error("--pretend is not allowed in a scheduled drill")
    if args.pause is not None and (args.kind != "rehearsal" or args.pause <= 0):
        parser.error("--pause is for rehearsals only, and must be more than 0 seconds")
    return args


def main(argv):
    args = _arguments(argv)
    with settings.Awake():
        try:
            with ledger.lock():
                return _night(args)
        except ledger.Locked as e:
            print(f"STOP: {e}. Nothing was done.")
            return 1


def _night(args):
    ledger.mark_interrupted()
    if already_done(args.kind):
        print("already done: tonight's scheduled drill has a verdict")
        ledger.save_missing_reports()
        return 0
    run = ledger.open_run(args.kind)
    run.update(verdict="not_tested", reason="interrupted",       # unless we get further
               planted=args.pretend, report_saved=None if args.pretend else False)
    ledger.save(run)
    try:
        if args.pause:
            print(f"pause     {args.pause} s (rehearsal)")
            time.sleep(args.pause)
        drill(run, args.pretend)
    finally:                                   # always finished, so an old success can't stay the newest
        run["stage"] = "report"
        run["headline"] = verdict.headline(run)
        run["state"], run["finished_at"] = "done", ledger.iso(settings.now())
        ledger.save(run)
    if not args.pretend:                       # a rehearsed bad night writes nothing to Box
        run["report_saved"] = ledger.save_report(run)
        ledger.save(run)
        if run["report_saved"]:
            ledger.save_missing_reports()
    seconds = run.get("recover_seconds")
    print(f"verdict   {run['verdict']}    {run['reason']}" + (f"    {seconds:g} s" if seconds is not None else ""))
    return 1 if run["verdict"] == "not_tested" else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
