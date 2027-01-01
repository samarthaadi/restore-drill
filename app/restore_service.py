"""The restore service on demo-app: python3 -m app.restore_service. It restores the last proven backup beside the
live app, checks it, and only then swaps it in. Everything before the swap works on copies in .restore/; only
swap() and undo() touch the live database and photo folder.

A swap first writes .restore/swap.json. As long as that file exists the swap may be half done, and undo() can put
the live app back from what it finds. Removing it, once Memos has opened, is the commit point."""
import errno
import hashlib
import http.client
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tarfile
import threading
import time
import traceback
import urllib.request
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from app import backup
from common import box, pg, recipe, settings

ERRORS = recipe.ERRORS                # the only words that leave this service; the details go to its own log
ID = re.compile(r"^\d{4}-\d\d-\d\dT\d{6}Z$")
JOB_ID = re.compile(r"^[0-9a-f]{16}$")   # made by the agent, so that a request sent again starts nothing new
SHA256 = re.compile(r"^[0-9a-f]{64}$")
POSTGRES = pg.env("postgres", "postgres")


class Stop(Exception):
    """A restore that stopped. KEY names its words in ERRORS."""

    def __init__(self, key):
        super().__init__(key)
        self.key = key


def work():
    """.restore/ in the live data folder: the copies, and the swap record."""
    return os.path.join(settings.MEMOS_DATA, ".restore")


def record_path():
    return backup.swap_record()


class Job:
    """One restore: what was asked, and how far it got."""

    def __init__(self, request):
        self.request = request
        self.id = request["job_id"]
        tag = settings.stamp(settings.now()).lower() + "-" + secrets.token_hex(2)    # two in one second differ
        self.record = {"db_new": "memos_restore_" + tag, "db_before": "memos_before_" + tag,
                       "assets_before": ".assets-before-" + tag}
        # live_untouched turns false once Memos is asked to stop (it may go late), or a half-done swap is repaired
        self.state, self.step, self.steps, self.error, self.live_untouched = "running", "start", [], None, True
        self.stopped = False              # Memos was seen gone: from here on the data may be changed

    def answer(self):
        return {"state": self.state, "step": self.step, "steps": list(self.steps), "error": self.error,
                "live_untouched": self.live_untouched}

    def timed(self, name, seconds):
        self.steps.append({"name": name, "seconds": round(seconds, 1)})


# Before the swap: copies only


def prepare(job):
    """Downloads the backup, checks its hashes, restores it into a new database and unpacks its photos into
    .restore/assets with the shared recipe, then checks the counts and every photo. The live app keeps running.
    A failure removes the copies and raises Stop. A swap left half done is undone first."""
    if os.path.exists(record_path()):
        job.live_untouched = False
        try:
            with open(record_path()) as f:
                _undo_patiently(json.load(f))
        except Exception as e:
            raise Stop("undo") from e
    shutil.rmtree(work(), ignore_errors=True)
    os.makedirs(work())
    new = job.record["db_new"]
    try:
        job.step, began = "download", time.monotonic()
        data, manifest = download(job.request)
        for name in ("memos.dump", "files.tar.gz"):
            with open(os.path.join(work(), name), "wb") as f:
                f.write(data[name])
        job.timed("download", time.monotonic() - began)
        job.step = "restore"
        try:
            pg.create_db(new)
        except pg.PgError as e:
            raise Stop("failed") from e
        try:
            recipe.run(job.request["recipe"], new, os.path.join(work(), "memos.dump"),
                       os.path.join(work(), "files.tar.gz"), work(), job.timed)
        except pg.PgError as e:
            raise Stop("restore") from e
        except (tarfile.TarError, EOFError, OSError, zlib.error) as e:
            raise Stop("disk" if getattr(e, "errno", None) == errno.ENOSPC else "unpack") from e
        os.makedirs(os.path.join(work(), "assets"), exist_ok=True)      # so undo can always tell if it moved
        job.step, began = "checks", time.monotonic()
        _check(job, manifest)
        job.timed("checks", time.monotonic() - began)
    except Exception:
        _drop(new)
        shutil.rmtree(work(), ignore_errors=True)
        raise


def download(request):
    """The backup's files {name: bytes} and its manifest. The dump and the photo archive must have the hashes in
    REQUEST, which are the proven ones. Stop if not."""
    try:
        folder = box.find_folder(settings.BOX_ROOT, "backups", request["backup_id"])
        files = {e["name"]: e for e in box.items(folder) if e.get("type") == "file"} if folder else {}
        if not all(name in files for name in ("memos.dump", "files.tar.gz", "manifest.json")):
            raise Stop("not_in_box")
        data = {name: box.download(files[name]["id"], files[name]["size"], files[name]["sha1"])
                for name in ("memos.dump", "files.tar.gz", "manifest.json")}
    except box.BoxError as e:
        raise Stop("box") from e
    for name, key in (("memos.dump", "dump_sha256"), ("files.tar.gz", "files_sha256")):
        if hashlib.sha256(data[name]).hexdigest() != request[key]:
            raise Stop("hash")
    try:
        manifest = json.loads(data["manifest.json"])
        if not isinstance(manifest, dict):
            raise ValueError("not an object")
    except ValueError as e:
        raise Stop("not_in_box") from e
    return data, manifest


def _check(job, manifest):
    """The restored copy has the proven row counts, and every photo in the manifest's list (if it has one)."""
    new = job.record["db_new"]
    try:
        tables = pg.profile(lambda sql: pg.psql(pg.env(new, "memos"), sql))
    except pg.PgError as e:
        raise Stop("failed") from e
    rows = lambda found: {name: t.get("rows") for name, t in found.items()}
    if rows(tables) != rows(job.request["expected"]["tables"]):
        raise Stop("counts")
    if "photos" in manifest and recipe.check_files(new, work(), manifest["photos"])["status"] != "pass":
        raise Stop("photos")


# The swap


def _exists(db):
    return pg.psql(POSTGRES, "SELECT count(*) FROM pg_database WHERE datname = :'db';", db=db) == "1"


def _answering():
    try:
        with urllib.request.urlopen(settings.MEMOS_URL + "/healthz", timeout=1) as r:
            return r.status == 200
    except (OSError, http.client.HTTPException):
        return False


def _service(what):
    """True if sprite-env services WHAT http exits 0."""
    try:
        return subprocess.run(settings.SPRITE_ENV + ["services", what, "http"], capture_output=True,
                              timeout=settings.MEMOS_STOP_S).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _running():
    """True unless no Memos process runs: by its path, as the service starts it, so "memos --version" doesn't
    count. A failed /healthz is no proof (a timeout, a 503), and pgrep that can't answer isn't either."""
    try:
        done = subprocess.run([settings.PGREP, "-f", "-x", re.sub(r"[][.*+?(){}|^$\\]", r"\\\g<0>", settings.MEMOS)],
                              capture_output=True, timeout=settings.COMMAND_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError):
        return True
    return done.returncode != 1                      # pgrep: 1 means none found


def _wait(done, seconds):
    """True once DONE() is true, asked for up to SECONDS."""
    deadline = time.monotonic() + seconds
    while not done():
        if time.monotonic() > deadline:
            return False
        time.sleep(settings.POLL_S)
    return True


def _stop():
    """Stops Memos and waits until its process is gone. True if it is."""
    _service("stop")                      # its exit says little: an already stopped service may fail it
    return _wait(lambda: not _running(), settings.MEMOS_STOP_S)


def _start():
    """Starts Memos and waits until it answers. True if it does."""
    return _service("start") and _wait(_answering, settings.MEMOS_START_S)


def _close(db):
    """No new sessions in DB, then the old ones end. Two calls: a session that reconnects in between is refused."""
    pg.psql(POSTGRES, 'ALTER DATABASE :"db" WITH ALLOW_CONNECTIONS false;', db=db)
    pg.psql(POSTGRES, "SELECT pg_terminate_backend(pid, 5000) FROM pg_stat_activity "
                      "WHERE datname = :'db' AND pid <> pg_backend_pid();", db=db)


def stop_app(job):
    # Live, the stop command only queues the stop and always exits 0, also when Memos is already stopped, and
    # Memos goes on answering for a while: only its process counts. As _stop(), but a stop that was accepted
    # may still land, so the live app counts as touched.
    if _service("stop"):
        job.live_untouched = False
    if not _wait(lambda: not _running(), settings.MEMOS_STOP_S):
        raise Stop("stop")
    job.stopped = True


def close_db(job):
    if _exists(settings.MEMOS_DB):
        _close(settings.MEMOS_DB)


# In one transaction: the live one (if there is one) becomes the one before, the new one becomes live.
RENAME_SQL = """SELECT count(*) = 1 AS has_live FROM pg_database WHERE datname = :'live' \\gset
BEGIN;
\\if :has_live
ALTER DATABASE :"live" RENAME TO :"before";
ALTER DATABASE :"before" WITH ALLOW_CONNECTIONS true;
\\endif
ALTER DATABASE :"new" RENAME TO :"live";
COMMIT;
"""


def rename_db(job):
    pg.psql(POSTGRES, RENAME_SQL, live=settings.MEMOS_DB, new=job.record["db_new"], before=job.record["db_before"])


def assets_aside(job):
    live = os.path.join(settings.MEMOS_DATA, "assets")
    if os.path.isdir(live):
        os.rename(live, os.path.join(settings.MEMOS_DATA, job.record["assets_before"]))


def assets_in(job):
    os.rename(os.path.join(work(), "assets"), os.path.join(settings.MEMOS_DATA, "assets"))


def clear_thumbnails(job):
    shutil.rmtree(os.path.join(settings.MEMOS_DATA, ".thumbnail_cache"), ignore_errors=True)


def start_app(job):
    if not _service("start"):
        raise Stop("opens")


def app_opens(job):
    # The counts were checked on the copy. Memos is open to its users again now, so a count could already be
    # one more: only see that it answers and is set up (an empty database looks healthy too).
    if not _wait(_answering, settings.MEMOS_START_S):
        raise Stop("opens")
    try:
        with urllib.request.urlopen(settings.MEMOS_URL + "/api/instance/profile", timeout=settings.HTTP_TIMEOUT_S) as r:
            set_up = json.loads(r.read()).get("needsSetup") is False
    except (OSError, ValueError, AttributeError, http.client.HTTPException):
        set_up = False
    if not set_up:
        raise Stop("opens")


SWAP_STEPS = [("stop_app", stop_app), ("close_db", close_db), ("rename_db", rename_db),
              ("assets_aside", assets_aside), ("assets_in", assets_in), ("clear_thumbnails", clear_thumbnails),
              ("start_app", start_app), ("app_opens", app_opens)]


def _durable(path, data):
    """Writes PATH so that it survives a crash: the file, then its folder."""
    with open(path + ".tmp", "w") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(path + ".tmp", path)
    _sync(os.path.dirname(path))


def _sync(folder):
    fd = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _forget():
    """Removes the swap record, for good."""
    if os.path.exists(record_path()):
        os.unlink(record_path())
        _sync(work())


def swap(job):
    """Stops Memos, swaps in the new database and photo folder, and starts Memos again. Any failure is undone;
    a kill is repaired at the next start or Restore. What was replaced is kept until the next restore succeeds."""
    record = job.record
    job.step, began = "swap", time.monotonic()
    try:
        _durable(record_path(), json.dumps(record))      # before anything is changed
        for _, step in SWAP_STEPS:
            step(job)
        os.sync()                                         # the photos moved in are on disk before the commit
        _forget()                                         # the commit point
    except Exception as e:
        key = e.key if isinstance(e, Stop) else "swap"
        if not job.stopped:                               # Memos was never seen gone: no data was changed
            answering = _start()                          # the stop may still land: nobody else would start it
            job.live_untouched = job.live_untouched and answering
            try:
                _forget()
                _drop(record["db_new"])
                shutil.rmtree(work(), ignore_errors=True)
            except Exception as again:                    # leftovers only: the next start or Restore removes them
                _log(job, again)
            raise Stop(key if answering else "not_answering") from e
        try:
            answering = _undo_patiently(record)
        except Exception as again:
            raise Stop("undo") from again
        raise Stop(key if answering else "not_answering") from e
    job.timed("swap", time.monotonic() - began)
    try:                                                  # the restore is done: leftovers only go to the log
        shutil.rmtree(work(), ignore_errors=True)
        earlier = pg.psql(POSTGRES, r"SELECT datname FROM pg_database WHERE datname LIKE 'memos\_before\_%';")
        for db in earlier.split():
            if db != record["db_before"]:
                _drop(db)
        for name in os.listdir(settings.MEMOS_DATA):
            if name.startswith(".assets-before-") and name != record["assets_before"]:
                shutil.rmtree(os.path.join(settings.MEMOS_DATA, name))
    except Exception as e:
        _log(job, e)


# Back again


# If the new database is gone it was renamed in: rename it out, and the one before (if any) back.
UNDO_SQL = """SELECT count(*) = 1 AS has_live FROM pg_database WHERE datname = :'live' \\gset
SELECT count(*) = 1 AS has_before FROM pg_database WHERE datname = :'before' \\gset
BEGIN;
\\if :has_live
ALTER DATABASE :"live" RENAME TO :"new";
\\endif
\\if :has_before
ALTER DATABASE :"before" RENAME TO :"live";
\\endif
COMMIT;
"""


def undo(record):
    """Puts the live app back as it was before the swap in RECORD, while its record file exists. It decides from
    what is really there, never from which step ran, so it is safe twice and from any half-way point, its own
    too. "The new database is gone" means "it was renamed in", so it is dropped only once the record is gone.
    True if Memos answers."""
    if not _stop():                       # never touch anything under a running Memos
        raise RuntimeError("Memos did not stop")
    live, new = settings.MEMOS_DB, record["db_new"]
    if not _exists(new):                  # the rename happened: the live database is the new one
        if _exists(live):
            _close(live)
        pg.psql(POSTGRES, UNDO_SQL, live=live, new=new, before=record["db_before"])
    if _exists(live):
        pg.psql(POSTGRES, 'ALTER DATABASE :"db" WITH ALLOW_CONNECTIONS true;', db=live)
    assets, incoming = os.path.join(settings.MEMOS_DATA, "assets"), os.path.join(work(), "assets")
    aside = os.path.join(settings.MEMOS_DATA, record["assets_before"])
    # prepare() always leaves .restore/assets, so if it is gone the new photos were moved in. If the old ones
    # are aside, whatever is in their place goes with the copies: the new photos, or a folder a Memos made.
    if os.path.isdir(assets) and (not os.path.isdir(incoming) or os.path.isdir(aside)):
        os.rename(assets, incoming if not os.path.isdir(incoming) else
                  os.path.join(work(), "in-the-way-" + secrets.token_hex(4)))
    if os.path.isdir(aside):
        os.rename(aside, assets)
    answering = _start()
    _forget()                             # the data is back: from here on only leftovers, which repair() removes too
    try:
        _drop(new)
        shutil.rmtree(work(), ignore_errors=True)
    except Exception as e:
        print(f"undo: leftovers stay: {pg.scrub(str(e))}", file=sys.stderr, flush=True)
    return answering


def _undo_patiently(record):
    """undo(), tried again for a while: a short Postgres outage must not leave Memos stopped."""
    deadline = time.monotonic() + settings.MEMOS_START_S
    while True:
        try:
            return undo(record)
        except Exception as e:
            if time.monotonic() > deadline:
                raise
            print(f"undo: trying again: {pg.scrub(str(e))}", file=sys.stderr, flush=True)
            time.sleep(settings.POLL_S)


def _drop(db):
    pg.psql(POSTGRES, 'DROP DATABASE IF EXISTS :"db" WITH (FORCE);', db=db)


def repair():
    """At every start: undoes a swap that was recorded as started and never finished. Without a record it only
    removes the copies of a prepare that was cut short, and never stops Memos. It waits for the lock, so it can't
    end the sessions of a running backup."""
    with backup.lock():
        if os.path.exists(record_path()):
            with open(record_path()) as f:
                _undo_patiently(json.load(f))
            return
        for db in pg.psql(POSTGRES, r"SELECT datname FROM pg_database WHERE datname LIKE 'memos\_restore\_%';").split():
            _drop(db)
        shutil.rmtree(work(), ignore_errors=True)


# The service


JOBS = {}


def _log(job, e):
    """The details, only in this service's own log, scrubbed of row data."""
    text = "".join(traceback.format_exception(e))
    print(f"restore {job.id}: {pg.scrub(text)}", file=sys.stderr, flush=True)


def _run(job, held):
    """PREPARE and SWAP, held awake and holding the lock HELD. The answer changes only once both are let go."""
    state, error = "done", None
    try:
        with settings.Awake():
            try:
                prepare(job)
                swap(job)
            except Exception as e:
                _log(job, e)
                state, error = "error", ERRORS[e.key if isinstance(e, Stop) else "failed"]
    finally:
        held.close()
    job.state, job.error = state, error


def readable(request):
    """True if a restore request has every part, in the right shape, and an allowed recipe."""
    try:
        recipe.validate(request["recipe"], {})
        tables = request["expected"]["tables"]
        return bool(ID.match(request["backup_id"]) and SHA256.match(request["dump_sha256"])
                    and SHA256.match(request["files_sha256"]) and isinstance(tables, dict) and tables
                    and all(isinstance(t, dict) and type(t.get("rows")) is int for t in tables.values()))
    except (KeyError, TypeError, recipe.RecipeRefused):
        return False


class Handler(BaseHTTPRequestHandler):
    timeout = settings.REQUEST_TIMEOUT_S

    def do_GET(self):
        if self._public():
            return
        if self.path == "/health":
            try:
                notes = int(pg.psql(pg.env(settings.MEMOS_DB, "memos"), "SELECT count(*) FROM memo m WHERE NOT EXISTS "
                                    "(SELECT 1 FROM memo_relation r WHERE r.memo_id = m.id AND r.type = 'COMMENT');"))
            except (pg.PgError, ValueError):
                notes = None
            self._send(200, {"ok": True, "notes": notes})
        elif self.path.startswith("/restore/") and self.path[len("/restore/"):] in JOBS:
            self._send(200, JOBS[self.path[len("/restore/"):]].answer())
        else:
            self._send(404)

    def do_POST(self):
        if self._public():
            return
        if self.path != "/restore":
            return self._send(404)
        try:
            request = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
        except ValueError:
            request = None
        if not (isinstance(request, dict) and readable(request) and isinstance(request.get("job_id"), str)
                and JOB_ID.match(request["job_id"])):
            return self._send(400)
        if request["job_id"] in JOBS:                # sent again: its answer got lost on the way
            return self._send(202, {"job_id": request["job_id"]})
        try:
            held = backup.lock(wait=False)          # a restore refuses rather than waits
        except BlockingIOError:
            return self._send(409)
        job = Job(request)
        JOBS[job.id] = job
        threading.Thread(target=_run, args=(job, held), daemon=True).start()
        self._send(202, {"job_id": job.id})

    def _public(self):
        """Fly adds this header to requests from the internet. Only the agent may call this service."""
        if "x-sprite-public-internet" in self.headers:
            self._send(403)
            return True
        return False

    def _send(self, status, answer=None):
        body = json.dumps(answer).encode() if answer is not None else b""
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def serve(port):
    deadline = time.monotonic() + settings.MEMOS_START_S
    while not pg.ready() and time.monotonic() < deadline:     # at boot, as Memos does: systemd starts Postgres
        time.sleep(1)
    repair()                              # first: a swap cut short by a restart is put back
    ThreadingHTTPServer((settings.LISTEN_HOST, port), Handler).serve_forever()


if __name__ == "__main__":
    sys.exit(serve(settings.RESTORE_PORT))
