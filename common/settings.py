"""Every name, path, limit and address in one place. Each one can be changed with RD_<NAME>."""
import datetime
import json
import os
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
PG_BIN = _get("PG_BIN", "/usr/lib/postgresql/17/bin")
PGREP = _get("PGREP", "pgrep")
CURL = _get("CURL", "curl")
MEMOS = _get("MEMOS", "/usr/local/bin/memos")
GATEWAY_URL = _get("GATEWAY_URL", "http://sprite.internal/v1/gateway/list")
INTERNET_TARGETS = _get("INTERNET_TARGETS", "https://example.com https://1.1.1.1").split()
COMMAND_TIMEOUT_S = float(_get("COMMAND_TIMEOUT_S", "3"))   # for each question /health asks

# The agent's side of the wipe, and its pages
BENCH_URL = _get("BENCH_URL", "http://bench--drill-bench.sprite.internal")
BENCH_SPRITE = _get("BENCH_SPRITE", "drill-bench")
HTTP_TIMEOUT_S = float(_get("HTTP_TIMEOUT_S", "10"))       # each try; one call to a waking bench once hung 30 s
POLL_S = float(_get("POLL_S", "2"))
WAKE_PATIENCE_S = float(_get("WAKE_PATIENCE_S", "60"))
WIPE_PATIENCE_S = float(_get("WIPE_PATIENCE_S", "180"))
RESTORE_TIMEOUT_S = float(_get("RESTORE_TIMEOUT_S", "120"))


def now():
    return datetime.datetime.now(datetime.timezone.utc)


def stamp(dt):
    """A backup or run ID: 2027-01-01T020003Z."""
    if dt.utcoffset() is None:
        raise ValueError("a time without a time zone can't be stamped")
    return dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H%M%SZ")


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
