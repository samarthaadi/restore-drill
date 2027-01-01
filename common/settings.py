"""Every name, path, limit and address in one place. Each one can be changed with RD_<NAME>."""
import datetime
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import threading


def _get(name, default):
    return os.environ.get("RD_" + name, default)


BASE = _get("BASE", "/home/sprite/rd-data")           # config.json and runs/ on drill-agent
SPRITE_ENV = shlex.split(_get("SPRITE_ENV", "/.sprite/bin/sprite-env"))   # a command and its first arguments
AWAKE_TIMEOUT_S = float(_get("AWAKE_TIMEOUT_S", "30"))
AWAKE_RENEW_S = float(_get("AWAKE_RENEW_S", "300"))
LISTEN_HOST = _get("LISTEN_HOST", "0.0.0.0")           # Sprite services must listen on every address
REQUEST_TIMEOUT_S = float(_get("REQUEST_TIMEOUT_S", "30"))   # so a silent client can't hold a thread for ever

# The bench
BENCH_PORT = int(_get("BENCH_PORT", "8090"))
BENCH_HOME = _get("BENCH_HOME", "/home/sprite")      # where restored-* photo folders are made
MARKER = _get("MARKER", "/home/sprite/rd-dirty")     # only a real wipe removes it
BENCH_MIN_FREE_MB = int(_get("BENCH_MIN_FREE_MB", "500"))   # less free disk than this, and a problem is the bench's
BENCH_FILES = _get("BENCH_FILES", "/home/sprite/rd-incoming")   # the three files of the backup being tried
PG_BIN = _get("PG_BIN", "/usr/lib/postgresql/17/bin")
PG_TIMEOUT_S = float(_get("PG_TIMEOUT_S", "600"))     # each psql, pg_dump or pg_restore
PGREP = _get("PGREP", "pgrep")
CURL = _get("CURL", "curl")
MEMOS = _get("MEMOS", "/usr/local/bin/memos")
MEMOS_START_S = float(_get("MEMOS_START_S", "30"))
BENCH_MEMOS_PORT = int(_get("BENCH_MEMOS_PORT", "8085"))    # the restored copy's Memos, on the bench, at 127.0.0.1
MEMOS_DB = _get("MEMOS_DB", "memos")                    # the live app's database, on demo-app
MEMOS_DATA = _get("MEMOS_DATA", "/home/sprite/memos-data")   # the live app's data folder, on demo-app
MEMOS_PORT = int(_get("MEMOS_PORT", "8080"))
MEMOS_URL = _get("MEMOS_URL", "http://127.0.0.1:8080")       # the live app, from demo-app itself
MEMOS_PATIENCE_S = float(_get("MEMOS_PATIENCE_S", "120"))    # while Memos answers 429
OWNER_PASSWORD = _get("OWNER_PASSWORD", "/home/sprite/owner-password")   # only with seed --create-owner
MEMOS_STOP_S = float(_get("MEMOS_STOP_S", "20"))        # a stopped service gets TERM, then up to 10 s before a kill
APP_LOCK = _get("APP_LOCK", "/home/sprite/rd-app.lock")      # on demo-app: a backup and a restore never overlap
RESTORE_PORT = int(_get("RESTORE_PORT", "8090"))
GATEWAY_URL = _get("GATEWAY_URL", "http://sprite.internal/v1/gateway/list")
INTERNET_TARGETS = _get("INTERNET_TARGETS", "https://example.com https://1.1.1.1").split()
COMMAND_TIMEOUT_S = float(_get("COMMAND_TIMEOUT_S", "3"))   # for each question /health asks

# The agent's side of the wipe, and its pages
BENCH_URL = _get("BENCH_URL", "http://bench--drill-bench.sprite.internal")
BENCH_SPRITE = _get("BENCH_SPRITE", "drill-bench")
RESTORE_URL = _get("RESTORE_URL", "http://restore--demo-app.sprite.internal")
HTTP_TIMEOUT_S = float(_get("HTTP_TIMEOUT_S", "10"))       # each try; one call to a waking bench once hung 30 s
POLL_S = float(_get("POLL_S", "2"))
WAKE_PATIENCE_S = float(_get("WAKE_PATIENCE_S", "60"))
WIPE_PATIENCE_S = float(_get("WIPE_PATIENCE_S", "180"))
RESTORE_TIMEOUT_S = float(_get("RESTORE_TIMEOUT_S", "120"))
SEND_TIMEOUT_S = float(_get("SEND_TIMEOUT_S", "120"))          # one file to the bench
ATTEMPT_PATIENCE_S = float(_get("ATTEMPT_PATIENCE_S", "900"))  # a restore and its checks

# Box, through Fly's connection. The address is looked up in GATEWAY_URL for every call.
BOX_ROOT = _get("BOX_ROOT", "restore-drill")
BOX_PATIENCE_S = float(_get("BOX_PATIENCE_S", "900"))     # Box down or renewing its sign-in
LATE_BACKUP_S = float(_get("LATE_BACKUP_S", "300"))       # no backup yet: look once more, this much later
SECOND_CHANCE_AT = "06:07"                                # the second-chance schedule, in config.json's zone
BOX_FIRST_WAIT_S = float(_get("BOX_FIRST_WAIT_S", "2"))   # then 4, 8 ... up to BOX_LONGEST_WAIT_S
BOX_LONGEST_WAIT_S = float(_get("BOX_LONGEST_WAIT_S", "30"))
BOX_TIMEOUT_S = float(_get("BOX_TIMEOUT_S", "120"))       # one request, uploads included
BOX_PART_BYTES = int(_get("BOX_PART_BYTES", str(32 * 1024 * 1024)))
MAX_FILE_BYTES = int(_get("MAX_FILE_BYTES", "30000000"))

# When a backup no longer looks like the last proven one (agent/verdict.py compare). Whole numbers, so exact.
FALL_ROWS = int(_get("FALL_ROWS", "3"))                   # memo, attachment, user, space: fewer rows by more than
FALL_PERCENT = int(_get("FALL_PERCENT", "10"))            # this many and this share of the old count
GROW_ROWS = int(_get("GROW_ROWS", "20"))                  # more rows by more than this many
GROW_PERCENT = int(_get("GROW_PERCENT", "50"))            # and this share of the old count
BLANK_ROWS = int(_get("BLANK_ROWS", "5"))                 # a column's blank values: at least this many more
BLANK_POINTS = int(_get("BLANK_POINTS", "5"))             # and a share higher by more than these points
EMPTY_NOTES = int(_get("EMPTY_NOTES", "5"))               # notes with no text: more than this many more
EMPTY_NOTES_PERCENT = int(_get("EMPTY_NOTES_PERCENT", "5"))   # and a share of the notes higher by more than these points

# The model, through Fly's connection. Its name and prices are in config.json, never here.
MODEL_TIMEOUT_S = float(_get("MODEL_TIMEOUT_S", "110"))         # the whole call: tries again and a slow answer too


def now():
    return datetime.datetime.now(datetime.timezone.utc)


def stamp(dt):
    """A backup or run ID: 2027-01-01T020003Z."""
    if dt.utcoffset() is None:
        raise ValueError("a time without a time zone can't be stamped")
    return dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H%M%SZ")


def unstamp(text):
    """The UTC time of a backup or run ID. ValueError if it isn't one."""
    if not isinstance(text, str) or len(text) != 18:
        raise ValueError(f"not a time stamp: {text!r}")
    return datetime.datetime.strptime(text, "%Y-%m-%dT%H%M%SZ").replace(tzinfo=datetime.timezone.utc)


RECORD_NAME = re.compile(r"^(\d{4}-\d\d-\d\dT\d{6})Z(?:-(\d+))?\.json$")     # a run's record; anything else isn't ours


def record_order(name):
    """2027-01-01T050002Z-10.json comes after 2027-01-01T050002Z-2.json, and that after 2027-01-01T050002Z.json."""
    stamp, n = RECORD_NAME.match(name).groups()
    return stamp, int(n or 1)


def config_path():
    return os.path.join(BASE, "config.json")


def load_config():
    try:
        with open(config_path()) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def write_json(path, obj):
    """Writes a temporary file, then renames it, so a reader never sees half a file."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(obj, f, indent=1)
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


class Awake:
    """Keeps this Sprite awake while a job runs: background work alone doesn't."""

    def __enter__(self):
        self._stop = threading.Event()
        self._call("--for", "15m")
        self._thread = threading.Thread(target=self._renew, daemon=True)    # daemon: never holds up the exit
        self._thread.start()
        return self

    def _renew(self):
        while not self._stop.wait(AWAKE_RENEW_S):
            self._call("--for", "15m")

    def __exit__(self, *exc):
        self._stop.set()
        self._thread.join(AWAKE_TIMEOUT_S)        # so that a renewal can't land after the release
        self._call("--release")

    def _call(self, *args):
        """A failed keep-awake only risks a nap, so warn and let the job go on."""
        command = SPRITE_ENV + ["keep-awake", *args]
        try:
            code = subprocess.run(command, timeout=AWAKE_TIMEOUT_S, capture_output=True).returncode
        except (OSError, subprocess.SubprocessError) as e:
            code = e
        if code != 0:
            print(f"warning: keep-awake {' '.join(args)} failed ({code}); going on", file=sys.stderr)


# The keys config.json may hold, and the type of each value.
KEYS = {"clean_checkpoint": str, "code": str, "timezone": str, "backup_at": str, "drill_at": str,
        "model": str, "usd_in": float, "usd_out": float}


def _parse(key, text):
    if KEYS[key] is str:
        return text
    try:
        number = float(text)
    except ValueError:
        number = None
    if number is None or not 0 <= number < float("inf"):      # also refuses nan
        sys.exit(f"{key} must be a number of dollars, 0 or more, not {text!r}")
    return number


def main(argv):
    command, key, *value = argv
    if key not in KEYS:
        sys.exit(f"unknown setting: {key}")
    if command == "get":
        print(load_config().get(key, ""))     # empty for a missing key: update_bench relies on it
        return 0
    if command == "set":
        config = load_config()
        config[key] = _parse(key, value[0])
        write_json(config_path(), config)
        return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
