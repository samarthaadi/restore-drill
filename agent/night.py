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

from agent import bench_client, ledger, model, verdict
from common import box, recipe, settings

HEADLINE_KINDS = ("nightly", "second_chance", "manual")      # the kinds that may be the headline
DISPLAY = [{"id": "arrived", "label": "The backup arrived", "status": "pass", "detail": "", "expected": None,
            "actual": None},
           {"id": "same_file", "label": "It is the same file that was made", "status": "pass", "detail": "",
            "expected": None, "actual": None}]
LOOKS_LIKE = {"id": "looks_like_last_proven", "label": "It looks like the last good backup", "expected": None,
              "actual": None}
RETRY = ("wipe_not_proven", "check_missing")                   # one more try, then Not tested
OLDER = 5                                                      # older backups tried, then the last proven one
ON_THE_BENCH = ("restore_failed", "counts_differ", "app_did_not_open", "photo_files_missing")


def drill(run, pretend=None):
    """Fills RUN as the drill goes. The verdict is set only once it is final, so a drill that stops halfway stays
    Not tested, and a missing result is never a pass. Gives (the manifest of a backup that passed tonight and is
    to become the last proven one, with the recipe it passed with, or None; the lines about the older backups)."""
    night = {"interrupted": False, "box": None, "last_proven": None, "arrival": None, "download": None,
             "bench": None, "checks": [], "photo_list": False, "last_proven_fails_too": False,
             "replay_unfinished": False}

    def stop():
        run["verdict"], run["reason"] = verdict.decide(night)
        return None, []

    run["stage"] = "box"
    folders = _backups(night, pretend)
    if folders is None:
        return stop()
    try:
        proven = ledger.last_good()
    except ledger.LastGoodUnreadable as e:
        night["last_proven"] = "unreadable"
        print(f"last good {e}")
        return stop()
    except box.BoxError as e:
        night["box"] = "signin" if isinstance(e, box.BoxSignin) else "unavailable"
        print(f"box       the last good record could not be read: {e}")
        return stop()
    night["last_proven"] = "found" if proven else "none"
    run["last_proven"] = {"backup_id": proven["backup_id"], "taken_at": proven["taken_at"], "tried_tonight": False} \
        if proven else None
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
    usable = proven and proven["backup_id"] in {f.backup_id for f in folders if f.finished}
    if proven and not usable:
        run["last_proven"] = {"unusable": True}          # gone from Box: never promised again
    passed = None
    if backup:
        run["backup_id"] = backup.backup_id
        run["later_unfinished"] = [f.backup_id for f in folders if not f.finished and f.backup_id > backup.backup_id]
        run["stage"] = "download"
        try:
            decided, manifest, run["findings"] = _try(run, backup, night, proven, pretend)
        finally:                                          # after the try, and only its name: it decides nothing
            if not pretend and "PLANTED.txt" in backup.files:
                run["planted"] = "PLANTED.txt"
        passed = manifest if decided[0] == "recoverable" else None
        if proven and proven["backup_id"] == backup.backup_id and decided[1] in ON_THE_BENCH:
            night["last_proven_fails_too"] = True          # the same file passed before: the bench is the suspect
            decided = verdict.decide(night)
    else:
        decided = verdict.decide(night)
    walked = []
    # Looks wrong walks back only if Restore has no last proven backup to use.
    if decided[0] in ("broken", "no_backup") or (decided[0] == "looks_wrong" and not usable):
        passed, walked = walk_back(run, folders, night, proven, pretend)
        decided = verdict.decide(night) if night["last_proven_fails_too"] else decided
    run["verdict"], run["reason"] = decided
    if passed is None:
        return None, walked
    run["recover_seconds"] = _recover_seconds(run["attempts"][-1])
    if proven and proven["backup_id"] == passed["backup_id"]:
        run["last_proven"]["tried_tonight"] = True
        return None, walked
    # the walk gets past the last proven one only if it is gone or damaged; an older one was compared with nothing
    compared = proven if proven and proven["backup_id"] <= passed["backup_id"] else None
    return {**passed, "recipe": _recipe(proven), "high_water": verdict.raise_high_water(compared, passed)}, walked


def _recipe(proven):
    """The recipe every attempt uses: the last proven backup's, or the default."""
    return (proven or {}).get("recipe", recipe.DEFAULT)


def _recover_seconds(attempt):
    """Download, restore and checks, from measured stages. The wipe isn't in it: a real recovery needs none."""
    timings = attempt["timings"]
    return round(sum(timings.get(k, 0) for k in ("download_s", "restore_db_s", "unpack_files_s", "checks_s")), 1)


def walk_back(run, folders, tonight, proven, pretend=None):
    """Tries older finished backups, newest first, up to five, then the last proven one if it wasn't among them,
    each the way tonight's was. Stops at the first that passes, or when the drill can't go on. Sets
    run["walk_back"], and TONIGHT's last_proven_fails_too if the last proven one fails on the bench. Gives (the
    manifest that passed, or None; the lines to print)."""
    run["stage"] = "walk_back"
    older = [f for f in folders if f.finished and f.backup_id != run.get("backup_id")]
    chosen = older[:OLDER] + [f for f in older[OLDER:] if proven and f.backup_id == proven["backup_id"]]
    walk = run["walk_back"] = {"result": "none", "backup_id": None, "taken_at": None, "tried": 0}
    lines = []
    for backup in chosen:
        night = {**tonight, "box": "ok", "arrival": "finished", "download": None, "bench": None, "checks": [],
                 "last_proven_fails_too": False}
        walk["tried"] += 1
        (said, reason), manifest, _ = _try(run, backup, night, proven, pretend)
        if said == "recoverable":
            lines.append(f"walk back {backup.backup_id}    recoverable    {_recover_seconds(run['attempts'][-1]):g} s")
            walk.update(result="found", backup_id=backup.backup_id, taken_at=manifest["taken_at"])
            return manifest, lines
        lines.append(f"walk back {backup.backup_id}    {said}    {reason}")
        if proven and backup.backup_id == proven["backup_id"] and reason in ON_THE_BENCH:
            walk["result"] = "cut_short"            # the last proven one fails too: the bench is the likelier fault
            tonight["last_proven_fails_too"] = True
            return None, lines
        if said == "not_tested":
            walk["result"] = "cut_short"
            return None, lines
    return None, lines


def _try(run, backup, night, proven, pretend):
    """Downloads BACKUP into a fresh work folder, then up to two tries on a freshly wiped bench. It is compared only
    with a last proven backup (PROVEN) that isn't newer than it. If BACKUP is the last proven one but incomplete or
    changed, run["last_proven"] becomes unusable. Fills NIGHT, and gives (verdict.decide(NIGHT), the manifest, the
    findings)."""
    own = proven and proven["backup_id"] == backup.backup_id
    compare = proven if proven and proven["backup_id"] <= backup.backup_id else None
    night["last_proven"] = "found" if compare else "none"
    work = tempfile.mkdtemp(dir=_work_folder())
    try:
        began = time.monotonic()
        night["download"], manifest = download(backup, work, night)
        download_s = round(time.monotonic() - began, 1)
        if night["download"] == "ok" and own and (manifest["dump"]["sha256"], manifest["files"]["sha256"]) != \
                (proven["dump_sha256"], proven["files_sha256"]):
            print("download  the same name as the last good backup, but other files")
            night["download"] = "checksum_differs"
        if night["download"] != "ok":
            decided = verdict.decide(night)
            if own and decided[1] in ("backup_incomplete", "checksum_differs"):
                run["last_proven"] = {"unusable": True}
            return decided, manifest, []
        print("download  3 files, SHA-1 and SHA-256 match")
        night["photo_list"] = "photos" in manifest         # then the photo check must have run
        if run["stage"] == "download":
            run["stage"] = "bench"
        for _ in range(2):
            night["bench"], night["checks"], findings = try_backup(run, backup, manifest, work, pretend, compare,
                                                                   _recipe(proven))
            decided = verdict.decide(night)
            if decided[1] not in RETRY:
                break
        run["attempts"][-1]["timings"]["download_s"] = download_s
        return decided, manifest, findings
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


def try_backup(run, backup, manifest, work, pretend=None, proven=None, chosen=recipe.DEFAULT):
    """One try on a freshly wiped bench with the recipe CHOSEN: (bench outcome, checks, findings). PROVEN is the
    last proven record to compare with, or None if there is none to compare with."""
    attempt = {"backup_id": backup.backup_id, "recipe_origin": chosen["origin"], "wipe": None, "isolation": None,
               "checks": [], "timings": {}, "usual_check": None}
    run["attempts"].append(attempt)
    checkpoint = settings.load_config().get("clean_checkpoint")
    if not checkpoint:
        print("STOP: clean_checkpoint is not set in config.json. Run update_bench first.")
        return "wipe_not_proven", [], []
    problem = bench_client.wipe_and_isolate(attempt, checkpoint, pretend)
    if problem:
        return {"wipe_not_proven": "wipe_not_proven", "bench_not_isolated": "not_isolated"}[problem], [], []
    try:
        bench_client.send_files(work, manifest)
        answer = bench_client.attempt(chosen)
    except bench_client.BenchError as e:
        print(f"restore   no result: {e}")
        return "ok", [], []                        # the wipe was proven; the checks are missing
    checks = answer.get("checks") if isinstance(answer.get("checks"), list) else []
    profile = answer.get("profile") if isinstance(answer.get("profile"), dict) else {}
    statuses = {c.get("id"): c for c in checks if isinstance(c, dict)}
    restores, counts, photos = (statuses.get(k, {}) for k in ("restores", "counts", "photo_files"))
    looks, findings = _looks_like(proven, profile, restores, counts)
    attempt["checks"] = DISPLAY + checks + [looks]
    attempt["timings"] = {k: v for k, v in (answer.get("timings") or {}).items() if type(v) in (int, float)}
    attempt["facts"] = {"expected": manifest["facts"], "restored": profile.get("facts")}
    # Only shown, never a check: an odd value counts as missing and costs nothing.
    usual, arrived = answer.get("usual_check"), answer.get("arrived")
    looked = usual.get("list_exit") if isinstance(usual, dict) else None
    attempt["usual_check"] = {"list_exit": looked if type(looked) is int else None}
    memo = arrived.get("memo") if isinstance(arrived, dict) else None
    if restores.get("status") == "fail" and type(memo) is int and memo >= 0:     # memo rows against memo rows
        attempt["facts"] = {"expected": {**manifest["facts"], "notes": manifest["tables"].get("memo", {}).get("rows")},
                            "restored": {"notes": memo}}
    print(f"restore   {'ok' if restores.get('status') == 'pass' else restores.get('status')}"
          f"    counts  {counts.get('detail') or counts.get('status')}    photos  {photos.get('status')}")
    return "ok", attempt["checks"], findings


def _looks_like(proven, profile, restores, counts):
    """The looks_like_last_proven check, and its findings. Judged only once the restore and the counts passed."""
    if (restores.get("status"), counts.get("status")) != ("pass", "pass"):
        return {**LOOKS_LIKE, "status": "not_checked", "detail": "not run, because an earlier check did not pass"}, []
    restored = {"tables": profile.get("tables"), "facts": profile.get("facts")}
    if not verdict.comparable(restored):
        return {**LOOKS_LIKE, "status": "error", "detail": "the restored copy's facts could not be read"}, []
    if proven and not verdict.comparable(proven):
        return {**LOOKS_LIKE, "status": "error", "detail": "the last good record can't be compared"}, []
    findings = verdict.compare(proven, restored)
    if findings:
        return {**LOOKS_LIKE, "status": "fail", "detail": " ".join(findings)}, findings
    if proven:
        return {**LOOKS_LIKE, "status": "pass", "detail": ""}, []
    return {**LOOKS_LIKE, "status": "not_checked", "detail": "there is no last good backup yet"}, []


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
    try:
        with ledger.lock(), settings.Awake():  # lock first: one refused must not release the holder's keep-awake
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
               planted=args.pretend, report_saved=None if args.pretend else False,
               last_proven={"unreadable": True}, findings=[])      # until the record is read: never "none"
    ledger.save(run)
    record, walked = None, []
    try:
        if args.pause:
            print(f"pause     {args.pause} s (rehearsal)")
            time.sleep(args.pause)
        record, walked = drill(run, args.pretend) or (None, [])
    finally:                                   # always finished, so an old success can't stay the newest
        run["stage"] = "report"
        run["headline"] = verdict.headline(run)
        run["state"], run["finished_at"] = "done", ledger.iso(settings.now())
        ledger.save(run)
    # Restore uses the record in Box, so only a run the page can show as its headline adds one.
    if record and not args.pretend and args.kind in HEADLINE_KINDS and ledger.save_last_good(run, record):
        run["last_proven"] = {"backup_id": record["backup_id"], "taken_at": record["taken_at"], "tried_tonight": True}
        ledger.save(run)
    # The verdict is saved: the model only explains it, and a slow or dead model changes nothing but this.
    if run["verdict"] != "recoverable" and not args.pretend:
        run["explanation"] = model.explain(model.facts(run)) or {"text": None}
        ledger.save(run)
    if not args.pretend:                       # a rehearsed bad night writes nothing to Box
        run["report_saved"] = ledger.save_report(run)
        ledger.save(run)
        if run["report_saved"]:
            ledger.save_missing_reports()
    print(_verdict_line(run))
    for line in walked:
        print(line)
    print(f"headline  {run['headline']}")
    return 1 if run["verdict"] == "not_tested" else 0


def _verdict_line(run):
    """The verdict, and the last line of the detail of tonight's failing check (scrubbed of row data by the bench;
    it is printed only here, never in the page or the report), or the time to get the data back."""
    checks = verdict.tonight(run).get("checks") or []
    detail = next((c.get("detail") for c in checks if isinstance(c, dict) and c.get("status") == "fail"), None)
    line = f"verdict   {run['verdict']}    {run['reason']}"
    if isinstance(detail, str) and detail.strip():
        return line + f"    {detail.strip().splitlines()[-1]}"
    seconds = run.get("recover_seconds")
    return line + (f"    {seconds:g} s" if run["verdict"] == "recoverable" and seconds is not None else "")


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
