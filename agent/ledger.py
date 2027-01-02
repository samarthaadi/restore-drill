"""Everything we remember: one JSON record per run, in BASE/runs/. One drill at a time: lock()."""
import contextlib
import fcntl
import json
import os
import re
import tempfile

from agent import verdict
from common import box, recipe, settings

KINDS = ("wipe_check", "nightly", "second_chance", "manual", "rehearsal", "gate")
SCHEDULED = ("nightly", "second_chance")          # the kinds the clock starts


def _folder():
    return os.path.join(settings.BASE, "runs")


def _path(run_id):
    return os.path.join(_folder(), run_id + ".json")


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _claim(stamp):
    """A new run ID: the stamp, or stamp-2, stamp-3 ... if a run already started in that second."""
    os.makedirs(_folder(), exist_ok=True)
    run_id, n = stamp, 1
    while True:
        try:
            os.close(os.open(_path(run_id), os.O_CREAT | os.O_EXCL | os.O_WRONLY))
            return run_id
        except FileExistsError:
            n += 1
            run_id = f"{stamp}-{n}"


def open_run(kind):
    if kind not in KINDS:
        raise ValueError(f"unknown kind of run: {kind}")
    started = settings.now()
    run = {"format": 1, "run_id": _claim(settings.stamp(started)), "kind": kind, "state": "running",
           "started_at": iso(started), "finished_at": None, "verdict": None, "reason": None,
           "planted": None, "attempts": []}
    save(run)
    return run


def save(run):
    settings.write_json(_path(run["run_id"]), run)


def _records():
    """(file name, record) of every readable run, newest first."""
    folder = _folder()
    names = os.listdir(folder) if os.path.isdir(folder) else []
    for name in sorted((n for n in names if settings.RECORD_NAME.match(n)), key=settings.record_order, reverse=True):
        try:
            with open(os.path.join(folder, name)) as f:
                run = json.load(f)
        except (OSError, ValueError):   # unreadable, half written or damaged: never take the page down for it
            continue
        if isinstance(run, dict):
            yield name, run


def latest(kinds, test=None):
    """The newest finished run of these kinds (for which TEST is true, if given), or None."""
    for _, run in _records():
        if run.get("kind") in kinds and run.get("state") == "done" and (not test or test(run)):
            return run
    return None


TIME = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")


def _time(text):
    """The time in TEXT (2027-01-01T05:00:02Z), or None if it isn't one."""
    try:
        return settings.unstamp(text.replace(":", "")) if isinstance(text, str) and TIME.match(text) else None
    except ValueError:                         # the right shape, but no such day or hour
        return None


def _started(run):
    return _time(run.get("started_at"))


def done_tonight(now):
    """True if a scheduled drill since the latest 02:00 has a verdict other than Not tested."""
    since = verdict.due(now)

    def tonight(run):
        started = _started(run)
        return (started is not None and started >= since and run.get("verdict") in verdict.FIRST_WORDS
                and run["verdict"] != "not_tested")
    return latest(SCHEDULED, tonight) is not None


ON_TIME_S = 3 * 3600


def nights(limit=30):
    """The scheduled nights, newest first: {time, verdict, kind}. A night runs from one 02:00 to the next, and a
    real verdict in it (the second chance's, say) takes the place of a Not tested. Only runs started within
    ON_TIME_S of drill_at count: a scheduled kind started by hand at another hour is not a night."""
    found = {}
    for _, run in _records():
        started = _started(run)
        if run.get("kind") not in SCHEDULED or run.get("state") != "done" or started is None:
            continue
        if (started - verdict.due(started, "drill_at")).total_seconds() >= ON_TIME_S:
            continue
        said = run.get("verdict") if run.get("verdict") in verdict.FIRST_WORDS else None
        night = verdict.due(started)
        if night not in found and len(found) == limit:
            break                              # newest first, so every night still to come is older
        held = found.get(night)
        if held is None or (held["verdict"] in (None, "not_tested") and said not in (None, "not_tested")):
            found[night] = {"time": run["started_at"], "verdict": said, "kind": run["kind"]}
    return [found[night] for night in sorted(found, reverse=True)]


OVERDUE_S = 26 * 3600


def overdue(now):
    """True if the newest finished scheduled drill started 26 hours ago or more. Never before the first one."""
    run = latest(SCHEDULED, lambda r: _started(r) is not None)
    return run is not None and (now - _started(run)).total_seconds() >= OVERDUE_S


class Locked(Exception):
    """Another drill holds the lock."""


_holding = False


@contextlib.contextmanager
def lock():
    """One drill at a time. The system lets go of it when the holder ends, also when it is killed."""
    global _holding
    os.makedirs(settings.BASE, exist_ok=True)
    with open(os.path.join(settings.BASE, "drill.lock"), "a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)     # also refused to a second lock() in this process
        except BlockingIOError:
            raise Locked("another drill is running")
        _holding = True
        try:
            yield
        finally:
            _holding = False


def mark_interrupted():
    """A run left at "running" was killed: the holder of the lock is the only drill alive. Only while holding it."""
    if not _holding:
        raise RuntimeError("mark_interrupted needs the lock")
    for name, run in _records():
        if run.get("state") == "running":
            run.update(state="done", verdict="not_tested", reason="interrupted")
            run["headline"] = verdict.headline(run)
            settings.write_json(os.path.join(_folder(), name), run)     # its own file, whatever its run_id says
            print(f"interrupted  run {name[:-5]} was left running; it is Not tested")


def markdown(run):
    """The report for Box. Made only from fixed words and checked values, as on the page (the same checks), so
    it holds no names, addresses or error text; the model's explanation only once checked. The loss is the one at
    drill time, so a second try is the same."""
    from agent import web                      # here: web reads the ledger
    finished = _time(run.get("finished_at"))
    view = web.public_view(run, finished or settings.now())
    lines = ["# Restore Drill report", "", f"**{view['headline']}**", ""]
    if view.get("planted"):
        lines += ["Planted by us for the demo.", ""]
    if view.get("accepted_at"):                # a report written after the owner accepted it
        lines += [web.accepted_words(view["accepted_at"]), ""]
    backup_id = run.get("backup_id") if _stamp(run.get("backup_id")) else None
    facts = [("Verdict", view.get("verdict") and f"{view['verdict']} ({view.get('reason')})"),
             ("Kind", view.get("kind")), ("Started", view.get("started_at")), ("Finished", view.get("finished_at")),
             ("Backup tried", backup_id),
             ("Last good backup", f"taken {view['last_proven_at']}" if view.get("last_proven_at") else view.get("loss_text"))]
    if view.get("last_proven_at") and finished:
        hours = verdict.loss_hours(view["last_proven_at"], finished)
        facts.append(("Loss at drill time", f"at most {hours} hour{'s' if hours != 1 else ''}" if hours
                      else "less than an hour"))
    if view.get("recover_seconds") is not None:
        whose = "the data" if view.get("verdict") == "recoverable" else "the older backup"
        facts.append((f"Getting {whose} back", f"{view['recover_seconds']:g} s"))
    if view.get("notes_expected") is not None and view.get("notes_restored") is not None:
        facts.append(("Notes", f"{view['notes_restored']} of {view['notes_expected']} came back"))
    later = run.get("later_unfinished") if isinstance(run.get("later_unfinished"), list) else []
    if [b for b in later if _stamp(b)]:
        facts.append(("A later upload did not finish", ", ".join(b for b in later if _stamp(b))))
    lines += [f"- {name}: {value}" for name, value in facts if value]
    if view.get("findings"):
        lines += ["", "## Findings", ""] + [f"- {f}" for f in view["findings"]]
    explained = view.get("explanation")                     # checked again by the view, as on the page
    if explained:
        lines += ["", "## Explanation", "", explained["text"] or "Explanation unavailable."]
        if explained["text"]:
            lines += ["", "Written by an AI model. Code decided the verdict."]
    if view.get("checks"):
        lines += ["", "## Checks", ""] + [f"- {c['label']}: {c['status']}" for c in view["checks"]]
    if view.get("stages"):
        lines += ["", "## Stages", ""] + [f"- {s['name']} {s['seconds']:g} s" for s in view["stages"]]
    return "\n".join(lines) + "\n"


def _stamp(text):
    try:
        return settings.unstamp(text)
    except ValueError:
        return None


class ReportProblem(Exception):
    """This report can't be saved, though Box itself answers."""


def _send_report(run):
    """Adds reports/<run_id>.md to Box; a second try finds its own file. Never replaces. Raises BoxUnavailable or
    BoxSignin if Box can't be used, ReportProblem for anything else."""
    if not isinstance(run.get("run_id"), str) or not settings.RECORD_NAME.match(f"{run['run_id']}.json"):
        raise ReportProblem("the run's ID can't be read")
    try:
        reports = box.folder("reports", box.folder(settings.BOX_ROOT, "0"))
        box.upload(reports, run["run_id"] + ".md", markdown(run).encode())
    except (box.BoxUnavailable, box.BoxSignin):
        raise
    except (box.BoxError, KeyError, TypeError, IndexError) as e:      # also an answer we can't read
        raise ReportProblem(str(e))
    print(f"report    reports/{run['run_id']}.md")


def save_report(run):
    """True if reports/<run_id>.md is in Box."""
    try:
        _send_report(run)
        return True
    except (box.BoxError, ReportProblem) as e:
        print(f"report    not saved: {e}")
        return False


def save_missing_reports():
    """Saves the reports that earlier runs couldn't, oldest first. Stops when Box can't be used; a report that
    can't be saved for another reason is skipped, so it never holds up the rest."""
    for name, run in reversed(list(_records())):
        if run.get("state") == "done" and run.get("report_saved") is False:
            try:
                _send_report({**run, "run_id": name[:-5]})      # named after its file, whatever it says inside
            except (box.BoxUnavailable, box.BoxSignin) as e:
                print(f"report    not saved: {e}")
                return
            except ReportProblem as e:
                print(f"report    run {name[:-5]} skipped: {e}")
                continue
            run["report_saved"] = True
            settings.write_json(os.path.join(_folder(), name), run)


class LastGoodUnreadable(Exception):
    """The newest last-good record in Box can't be read. It is never taken as "there is none"."""


def last_good():
    """The newest record in Box's last-good/, or None if there is none. Never an older one in its place: raises
    LastGoodUnreadable if the newest can't be read, BoxUnavailable or BoxSignin if Box can't be used."""
    from agent import night                    # here: night reads the ledger
    try:
        newest = box.newest_last_good()
        if newest is None:
            return None
        size, sha1 = newest.get("size"), newest.get("sha1")
        if not (type(size) is int and size >= 0 and isinstance(sha1, str)):
            raise box.BoxError(f"Box's entry for {newest['name']} could not be read")
        record = json.loads(box.download(newest["id"], size, sha1))
    except box.TransferFailed as e:
        raise LastGoodUnreadable(str(e))
    except (box.BoxUnavailable, box.BoxSignin):
        raise
    except box.BoxError as e:                  # an answer we can't read: Box's problem, as with the backups
        raise box.BoxUnavailable(str(e))
    except ValueError:                         # not JSON, or not text
        raise LastGoodUnreadable(f"last-good/{newest['name']} is not JSON")
    try:
        high = record.get("high_water", {})             # none: each table's own rows (records before slice 10)
        readable = (record["format"] == 1 and _stamp(record["backup_id"]) is not None
                    and _time(record["taken_at"]) is not None
                    and all(night.SHA256.match(str(record[k])) for k in ("dump_sha256", "files_sha256"))
                    and night._counts(record["tables"]) and isinstance(record["facts"], dict)
                    and isinstance(high, dict)
                    and all(t in verdict.WATCHED and verdict._whole(n) for t, n in high.items()))
        if "recipe" in record:                 # what Restore and the bench will run (slice 4); none is the default
            recipe.validate(record["recipe"], {})
    except (KeyError, TypeError, AttributeError, recipe.RecipeRefused):      # also a record that isn't a dict
        readable = False
    if not readable:
        raise LastGoodUnreadable(f"last-good/{newest['name']} has the wrong shape")
    return record


def _record(run_id, manifest, at, approved=None):
    """The last-good record of the backup of MANIFEST, proven AT by the run RUN_ID, with MANIFEST["recipe"] and
    MANIFEST["high_water"] (their callers add them). The one place such a record is made."""
    return {"format": 1, "backup_id": manifest["backup_id"], "taken_at": manifest["taken_at"], "proven_at": iso(at),
            "run_id": run_id, "dump_sha256": manifest["dump"]["sha256"], "files_sha256": manifest["files"]["sha256"],
            "tables": manifest["tables"], "facts": manifest["facts"], "recipe": manifest["recipe"],
            "photos": "pass" if "photos" in manifest else "not_checked",      # it passed: with a list, they did
            "high_water": manifest["high_water"], "approved": approved}


def save_last_good(run, manifest):
    """Adds last-good/<run_id>.json for the backup of MANIFEST, which passed tonight with MANIFEST["recipe"] and
    keeps MANIFEST["high_water"] (drill adds both). Never replaces. True if it is in Box; a Box problem is only
    printed, because the verdict doesn't depend on it."""
    record = _record(run["run_id"], manifest, settings.now())
    try:
        folder = box.folder("last-good", box.folder(settings.BOX_ROOT, "0"))
        box.upload(folder, run["run_id"] + ".json", json.dumps(record, indent=1).encode())
    except (box.BoxError, KeyError, TypeError, IndexError, ValueError) as e:
        print(f"last good not saved: {e}")
        return False
    print(f"last good last-good/{run['run_id']}.json, backup {manifest['backup_id']}")
    return True


# Slice 10: the owner says a change is real ("This is expected").
REFUSED = {"reason": "Type a reason, up to 300 characters.",
           "running": "A drill is running. Wait for its result, then try again.",
           "newer": "There is a newer result. Reload the page.",
           "photos": "The photos in this backup do not open, so it can't be accepted.",
           "only": "Only a backup that restores but looks wrong can be accepted.",
           "planted": "We broke this backup on purpose, so it can't be accepted.",
           "unreadable": "The last good record in Box can't be read, so nothing was changed.",
           "not_newer": "This backup is not newer than the last good one, so it can't be accepted.",
           "gone": "This backup can't be read in Box any more, so it can't be accepted.",
           "empty": "The app was empty when this backup was made, so it can't be accepted.",
           "box": "Box can't be reached right now, so nothing was changed.",
           "unconfirmed": "Box did not confirm it. Try again."}
CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


class Refused(Exception):
    """It can't be accepted, and nothing was changed. The message is fixed words."""


def reason(typed):
    """TYPED without the spaces around it, or None if it can't be the owner's reason."""
    typed = typed.strip() if isinstance(typed, str) else ""
    return typed if 0 < len(typed) <= 300 and not CONTROL.search(typed) else None


def approve(run_id, typed):
    """The owner says the change that made RUN_ID, the newest result, look wrong is real. Its backup becomes the
    last proven one: a new last-good record, named after this moment, whose high water starts again at its own
    rows. Then the run's record says so; its verdict stays. Holds the drill's lock throughout. Refused, with fixed
    words, when it can't be accepted, and then nothing was changed."""
    why = reason(typed)
    if why is None:
        raise Refused(REFUSED["reason"])
    try:
        with lock(), settings.Awake():         # lock first: one refused must not release the holder's keep-awake
            _approve(run_id, why)
    except Locked:
        raise Refused(REFUSED["running"])


def _approve(run_id, why):
    from agent import night                    # here: night reads the ledger
    name, run = next(((n, r) for n, r in _records()
                      if r.get("kind") in night.HEADLINE_KINDS and r.get("state") == "done"), (None, None))
    if name != f"{run_id}.json":
        raise Refused(REFUSED["newer"])
    if isinstance(run.get("approved"), dict):
        return                                 # done already
    if run.get("reason") == "photos_do_not_open":
        raise Refused(REFUSED["photos"])
    if (run.get("verdict"), run.get("reason")) != ("looks_wrong", "looks_wrong"):
        raise Refused(REFUSED["only"])
    if run.get("planted"):
        raise Refused(REFUSED["planted"])
    backup_id = run.get("backup_id")
    try:
        current = last_good()
        if current and current["backup_id"] == backup_id and current.get("approved"):
            return _accepted(name, run, current)        # an earlier press got through, but not the run's record
        if current and current["backup_id"] >= backup_id:
            raise Refused(REFUSED["not_newer"])
        found = [b for b in box.backups() if b.backup_id == backup_id]
        if found and "PLANTED.txt" in found[0].files:
            raise Refused(REFUSED["planted"])
        if not found or not {"memos.dump", "files.tar.gz"} <= set(found[0].files):
            raise Refused(REFUSED["gone"])
        with tempfile.TemporaryDirectory(dir=night._work_folder()) as work:
            manifest = json.loads(night._fetch(found[0], "manifest.json", work))
    except LastGoodUnreadable:
        raise Refused(REFUSED["unreadable"])
    except (KeyError, ValueError, box.TransferFailed):       # no manifest, not JSON, or damaged on the way twice
        raise Refused(REFUSED["gone"])
    except box.BoxError:
        raise Refused(REFUSED["box"])
    if not (night.readable(manifest, backup_id) and verdict.comparable(manifest)):
        raise Refused(REFUSED["gone"])
    if verdict.emptied(None, manifest):        # only its two facts: a whole table may go on purpose
        raise Refused(REFUSED["empty"])
    at = settings.now()
    record = _record(run_id, {**manifest, "recipe": night._recipe(current),
                              "high_water": verdict.raise_high_water(None, manifest)},
                     at, approved={"at": iso(at), "reason": why})
    try:
        box.upload(box.folder("last-good", box.folder(settings.BOX_ROOT, "0")), settings.stamp(at) + ".json",
                   json.dumps(record, indent=1).encode())
    except box.BoxError:
        try:
            record = last_good()               # its answer may be all that was lost
        except (LastGoodUnreadable, box.BoxError):
            record = None
        if not (record and record["backup_id"] == backup_id and record.get("approved")):
            raise Refused(REFUSED["unconfirmed"])
    _accepted(name, run, record)


def _accepted(name, run, record):
    """The run's record says that the backup of RECORD, a last-good record in Box, was accepted, and is now the
    last proven one. It didn't pass tonight."""
    run.update(approved=record["approved"], last_proven={"backup_id": record["backup_id"],
                                                          "taken_at": record["taken_at"], "tried_tonight": False})
    settings.write_json(os.path.join(_folder(), name), run)
