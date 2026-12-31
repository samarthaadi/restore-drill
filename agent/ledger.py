"""Everything we remember: one JSON record per run, in BASE/runs/."""
import json
import os
import re

from common import settings

KINDS = ("wipe_check", "nightly", "second_chance", "manual", "rehearsal", "gate")
RECORD_NAME = re.compile(r"^(\d{4}-\d\d-\d\dT\d{6})Z(?:-(\d+))?\.json$")     # anything else isn't ours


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


def latest(kinds, test=None):
    """The newest finished run of these kinds (for which TEST is true, if given), or None."""
    folder = _folder()
    names = os.listdir(folder) if os.path.isdir(folder) else []
    for name in sorted((n for n in names if RECORD_NAME.match(n)), key=_order, reverse=True):
        try:
            with open(os.path.join(folder, name)) as f:
                run = json.load(f)
        except (OSError, ValueError):   # unreadable, half written or damaged: never take the page down for it
            continue
        if isinstance(run, dict) and run.get("kind") in kinds and run.get("state") == "done" and (not test or test(run)):
            return run
    return None


def _order(name):
    """2027-01-01T050002Z-10 comes after 2027-01-01T050002Z-2."""
    stamp, n = RECORD_NAME.match(name).groups()
    return stamp, int(n or 1)
