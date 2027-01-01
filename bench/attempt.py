"""One restore on the bench, and its checks. It reports checks and counts, never row values."""
import http.client
import os
import secrets
import shutil
import socket
import tarfile
import time
import urllib.error
import zlib

from common import memos, pg, recipe, settings

LABELS = {"restores": "The database restores", "counts": "Row counts match", "app_opens": "The app opens",
          "photo_files": "Photo files are there and undamaged", "photos_open": "Photos open in the app"}


def check(id, status, detail="", expected=None, actual=None):
    return {"id": id, "label": LABELS[id], "status": status, "detail": detail, "expected": expected, "actual": actual}


def db_name(data_dir):
    """The restored database that belongs to a restored-<tag> folder."""
    return "restored_" + os.path.basename(data_dir)[len("restored-"):]


def run(manifest, chosen=None):
    """Restores the backup in BENCH_FILES into a new database and a new photo folder with the recipe CHOSEN (the
    default if None), then checks it."""
    data_dir = os.path.join(settings.BENCH_HOME, "restored-" + secrets.token_hex(4))
    db, done = db_name(data_dir), {}
    dump = os.path.join(settings.BENCH_FILES, "memos.dump")
    usual = {"list_exit": _quick_look(dump)}         # only shown, never a check; outside the restore's time
    began = time.monotonic()
    unpacked = None
    try:
        pg.create_db(db)
    except pg.PgError as e:                  # the bench makes the database: never the backup's fault
        why = bench_fault(str(e)) or "the database could not be made"
        restores = check("restores", "error", f"the bench failed ({why}): {e}")
    else:
        restores = check_restores(None)
        try:
            recipe.run(chosen or recipe.DEFAULT, db, dump, os.path.join(settings.BENCH_FILES, "files.tar.gz"),
                       data_dir, lambda step, seconds: done.update({step + "_s": round(seconds, 1)}))
        except pg.PgError as e:              # only the restore step runs Postgres
            restores = check_restores(e)
        except (tarfile.TarError, EOFError, OSError, zlib.error) as e:
            fault = bench_fault(str(e))
            unpacked = check("photo_files", "error" if fault else "fail",
                             fault or f"the photo archive could not be unpacked: {type(e).__name__}")
    timings = {"restore_db_s": round(time.monotonic() - began, 1), **done}      # each step's own, once it ran
    if restores["status"] != "pass":
        # Nothing is counted from a failed restore. The first check that isn't a pass decides the verdict.
        later = [check(id, "not_checked", "not run, because the database did not restore") for id in LABELS]
        return {"state": "done", "step": "restore_db", "data_dir": data_dir, "checks": [restores] + later[1:],
                "profile": None, "usual_check": usual, "arrived": _arrived(db), "timings": timings,
                "log": restores["detail"]}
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
    if unpacked is None:
        unpacked = recipe.check_files(db, data_dir, manifest["photos"]) if "photos" in manifest else \
            check("photo_files", "not_checked", "this backup is older than the photo check")
    app = check_app(db, data_dir, profile["facts"]) if counts["status"] == "pass" else \
        check("app_opens", "not_checked", "not run, because an earlier check did not pass")
    checks = [restores, counts, app, unpacked, check("photos_open", "not_checked", "comes in slice 9")]
    timings["checks_s"] = round(time.monotonic() - began, 1)
    return {"state": "done", "step": "checks", "data_dir": data_dir, "checks": checks, "profile": profile,
            "usual_check": usual, "timings": timings, "log": ""}


def check_app(db, data_dir, facts):
    """The app_opens check. A fail must happen twice, because a fault of the bench passes and a bad backup fails every
    time. Only a wrong number of notes is final at once."""
    first = _try_app(db, data_dir, facts)
    if first["status"] != "fail" or first["actual"] is not None:
        return first
    second = _try_app(db, data_dir, facts)
    return second if second["status"] == "fail" else \
        check("app_opens", "error", "the app check failed once and then did not")


def _try_app(db, data_dir, facts):
    """Memos on the restored copy, offline at 127.0.0.1. Everything that counts runs before it starts, and it is
    stopped whatever happens. Only counts and fixed words are kept."""
    token = expected = None
    if facts is None or facts["active_admins"]:
        try:
            expected = int(pg.psql(pg.env(db, "memos"), memos.LISTED_SQL))
            token = memos.add_token(db)
        except pg.PgTimeout:
            return _app_problem("error", "the notes could not be counted or the token made in time")
        except (pg.PgError, ValueError, LookupError) as e:
            fault = bench_fault(str(e))
            if fault:                        # otherwise the backup may lack what they need: Memos is asked all the same
                return check("app_opens", "error",
                             f"the bench failed ({fault}): the notes could not be counted or the token made")
    if not _port_free(settings.BENCH_MEMOS_PORT):
        return check("app_opens", "error", f"port {settings.BENCH_MEMOS_PORT} is taken")
    try:
        copy = memos.start(db, data_dir, settings.BENCH_MEMOS_PORT)
    except memos.Ended as e:
        return _app_problem("fail", str(e))
    except RuntimeError as e:
        return _app_problem("error", str(e))
    except OSError:
        return check("app_opens", "error", "the Memos program could not be run")
    try:
        found = memos.check_app(copy, facts, token, expected)
    except urllib.error.HTTPError as e:      # its body is never read: it may hold note text
        e.close()
        found = {"status": "error" if e.code < 500 else "fail", "detail": f"Memos answered {e.code}"}
    except LookupError:                      # our count or token could not be made
        found = {"status": "fail", "detail": "the app is set up, but there was nothing to list its notes with"}
    except OSError:
        found = {"status": "error", "detail": "Memos did not answer in time"}
    except (ValueError, http.client.HTTPException):          # cut off, or the wrong shape
        found = {"status": "fail", "detail": "Memos gave an answer that could not be read"}
    finally:
        code = copy.proc.poll()
        memos.stop(copy)
    if code is not None:                     # it was gone before we stopped it: that explains any answer
        found = {"status": "error", "detail": memos.KILLED} if code < 0 else \
            {"status": "fail", "detail": "Memos ended by itself during the checks"}
    return _app_problem(**found) if found["status"] != "pass" else check("app_opens", **found)


def _app_problem(status, detail, expected=None, actual=None):
    """A fail is the backup's only if the bench finds nothing wrong with itself."""
    fault = bench_fault(detail)
    if fault:
        return check("app_opens", "error", f"the bench failed ({fault}): {detail}")
    return check("app_opens", status, detail, expected, actual)


def _port_free(port):
    with socket.socket() as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)      # as Memos itself does
        try:
            s.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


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
