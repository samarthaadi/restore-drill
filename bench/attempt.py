"""One restore on the bench, and its checks. It reports checks and counts, never row values."""
import os
import secrets
import shutil
import tarfile
import time
import zlib

from common import pg, settings

LABELS = {"restores": "The database restores", "counts": "Row counts match", "app_opens": "The app opens",
          "photo_files": "Photo files are there and undamaged", "photos_open": "Photos open in the app"}
LATER = {"app_opens": 8, "photo_files": 4, "photos_open": 9}       # checks whose slice isn't built yet


def check(id, status, detail="", expected=None, actual=None):
    return {"id": id, "label": LABELS[id], "status": status, "detail": detail, "expected": expected, "actual": actual}


def db_name(data_dir):
    """The restored database that belongs to a restored-<tag> folder."""
    return "restored_" + os.path.basename(data_dir)[len("restored-"):]


def run(manifest):
    """Restores the backup in BENCH_FILES into a new database and a new photo folder, then checks it."""
    data_dir = os.path.join(settings.BENCH_HOME, "restored-" + secrets.token_hex(4))
    db, timings = db_name(data_dir), {}
    dump = os.path.join(settings.BENCH_FILES, "memos.dump")
    usual = {"list_exit": _quick_look(dump)}         # only shown, never a check; outside the restore's time
    began = time.monotonic()
    try:
        pg.create_db(db)
    except pg.PgError as e:                  # the bench makes the database: never the backup's fault
        why = bench_fault(str(e)) or "the database could not be made"
        restores = check("restores", "error", f"the bench failed ({why}): {e}")
    else:
        try:
            pg.restore(db, dump)
            failed = None
        except pg.PgError as e:
            failed = e
        restores = check_restores(failed)
    timings["restore_db_s"] = round(time.monotonic() - began, 1)
    if restores["status"] != "pass":
        # Nothing is counted from a failed restore. The first check that isn't a pass decides the verdict.
        later = [check(id, "not_checked", "not run, because the database did not restore") for id in LABELS]
        return {"state": "done", "step": "restore_db", "data_dir": data_dir, "checks": [restores] + later[1:],
                "profile": None, "usual_check": usual, "arrived": _arrived(db), "timings": timings,
                "log": restores["detail"]}
    began = time.monotonic()
    unpacked = _unpack(data_dir)
    timings["unpack_files_s"] = round(time.monotonic() - began, 1)
    began = time.monotonic()
    ask = lambda sql: pg.psql(pg.env(db, "memos"), sql)
    try:
        profile = {"tables": pg.profile(ask), "facts": None}
        counts = check_counts(profile["tables"], manifest)
    except pg.PgError as e:                  # it restored, but can't be counted: no result, so the drill's fault
        profile, counts = None, check("counts", "error", bench_fault(str(e)) or "the restored copy could not be counted")
    if profile:
        try:                                 # the facts need Memos's tables; a copy without them still has counts
            profile["facts"] = pg.facts(ask, manifest["taken_at"])
        except pg.PgError:
            pass
    checks = [restores, counts]
    checks += [unpacked if id == "photo_files" and unpacked else check(id, "not_checked", f"comes in slice {n}")
               for id, n in LATER.items()]
    timings["checks_s"] = round(time.monotonic() - began, 1)
    return {"state": "done", "step": "checks", "data_dir": data_dir, "checks": checks, "profile": profile,
            "usual_check": usual, "timings": timings, "log": ""}


def _quick_look(dump):
    """pg_restore --list's exit code, or None if it couldn't run."""
    try:
        return pg.list_exit(dump)
    except pg.PgError:
        return None


def _arrived(db):
    """{"memo": the rows that reached memo} after a failed restore, or None if they can't be counted. Only shown."""
    try:
        return {"memo": int(pg.psql(pg.env(db, "memos"), "SELECT count(*) FROM memo;"))}
    except (pg.PgError, ValueError):
        return None


def _unpack(data_dir):
    """Unpacks the photos into the new folder. None if that worked, else a failed photo_files check: a photo
    archive that can't be unpacked is never a pass, although the photo check itself comes in slice 4."""
    os.makedirs(data_dir)
    try:
        with tarfile.open(os.path.join(settings.BENCH_FILES, "files.tar.gz")) as tar:
            tar.extractall(data_dir, filter="data")          # refuses anything that would land outside it
        return None
    except (tarfile.TarError, EOFError, OSError, zlib.error) as e:
        fault = bench_fault(str(e))
        return check("photo_files", "error" if fault else "fail",
                     fault or f"the photo archive could not be unpacked: {type(e).__name__}")


def check_restores(error):
    """pass if pg_restore exited 0. fail if the backup is at fault, error if the bench is."""
    if error is None:
        return check("restores", "pass")
    fault = "it took too long" if isinstance(error, pg.PgTimeout) else bench_fault(str(error))
    detail = "\n".join(str(error).splitlines()[-5:])
    return check("restores", "error", f"the bench failed ({fault}): {detail}") if fault else check("restores", "fail", detail)


FAULT_WORDS = ("No space left on device", "connection to server", "server closed the connection",
               "terminating connection", "out of memory")


READY_TRIES = 3


def bench_fault(message):
    """Why a problem is the bench's fault and not the backup's, or None. Asked only after a problem."""
    for _ in range(READY_TRIES):              # one missed answer is no proof that Postgres is down
        if pg.ready():
            break
        time.sleep(1)
    else:
        return "Postgres does not answer"
    if shutil.disk_usage(settings.BENCH_HOME).free < settings.BENCH_MIN_FREE_MB * 1024 * 1024:
        return f"less than {settings.BENCH_MIN_FREE_MB} MB of disk is free"
    return next((words for words in FAULT_WORDS if words.lower() in message.lower()), None)


def check_counts(tables, manifest):
    """Every table in the manifest, with the same number of rows, and no other table."""
    try:
        expected = {name: t["rows"] for name, t in manifest["tables"].items()}
        if not all(type(rows) is int for rows in expected.values()):
            raise TypeError("rows that aren't whole numbers")
    except (AttributeError, KeyError, TypeError) as e:
        return check("counts", "error", f"the manifest's counts could not be read: {e}")
    actual = {name: t["rows"] for name, t in tables.items()}
    differ = [f"{name}: missing" if name not in actual else f"{name}: {actual[name]} rows, expected {rows}"
              for name, rows in sorted(expected.items()) if actual.get(name) != rows]
    differ += [f"{name}: not in the manifest" for name in sorted(set(actual) - set(expected))]
    same = len(expected) - sum(actual.get(name) != rows for name, rows in expected.items())
    detail = f"{same} of {len(expected)} tables match" + "".join(f"; {d}" for d in differ)
    return check("counts", "fail" if differ else "pass", detail, len(expected), same)
