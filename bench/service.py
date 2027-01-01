"""The bench's HTTP service: python3 -m bench.service. It only reports and marks; the agent does the wiping."""
import glob
import hashlib
import http.client
import json
import os
import secrets
import signal
import subprocess
import sys
import tempfile
import threading
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from bench import attempt
from common import memos, pg, recipe, settings

INSTANCE = secrets.token_hex(6)          # new every time the service starts, so a restart shows
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _code():
    """Which code is running: a hash over the names and contents of the .py files in common/ and bench/."""
    h = hashlib.sha256()
    for path in sorted(glob.glob("common/*.py", root_dir=ROOT) + glob.glob("bench/*.py", root_dir=ROOT)):
        with open(os.path.join(ROOT, path), "rb") as f:
            h.update(path.encode() + b"\0" + f.read() + b"\0")
    return h.hexdigest()[:7]


CODE = _code()
MEMOS_VERSION = None     # asked once in serve(): pgrep would count a "memos --version" call as a running Memos


def _run(command, timeout=None):
    """A finished command, or None if it couldn't run or took too long."""
    try:
        proc = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                                text=True, start_new_session=True)
    except OSError:
        return None
    try:
        out, _ = proc.communicate(timeout=timeout or settings.COMMAND_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)    # the whole group, so no child keeps the pipe open
        proc.communicate()
        return None
    return subprocess.CompletedProcess(command, proc.returncode, out)


def _ask(sql):
    """Postgres's answer as text, or None if it can't be asked."""
    done = _run([os.path.join(settings.PG_BIN, "psql"), "-X", "-w", "-At", "-U", "postgres", "-d", "postgres",
                 "-c", sql])
    return done.stdout.strip() if done and done.returncode == 0 else None


def leftovers():
    """What an earlier restore left behind: photo folders, databases and running Memos."""
    try:
        folders = sum(name.startswith("restored-") for name in os.listdir(settings.BENCH_HOME))
    except OSError:
        folders = None
    databases = _ask("SELECT count(*) FROM pg_database WHERE datname <> 'postgres' AND NOT datistemplate")
    found = _run([settings.PGREP, "-x", "memos"])
    memos = None
    if found and found.returncode in (0, 1):                 # pgrep: 1 means none found
        memos = len(found.stdout.split())
    if folders is None or memos is None or not (databases or "").isdigit():
        return -1                              # unknown is never clean
    return folders + int(databases) + memos


# curl exit codes that clearly mean "no connection". 6: the name can't be looked up. 7: refused.
# 35: the TLS handshake was cut, which is how Fly's deny rule ends a connection to a bare IP (seen live,
# together with 6 for the name). 28, a timeout, is not here: a slow but open connection ends the same way.
# Everything else, success and certificate errors (60) included, counts as open.
NO_CONNECTION = {6, 7, 35}


def _curl(url):
    # curl and not Python, because a DNS lookup in Python can outlast a socket timeout.
    seconds = settings.COMMAND_TIMEOUT_S
    done = _run([settings.CURL, "-sS", "-o", os.devnull, "-m", str(seconds), url], timeout=seconds + 2)
    return done.returncode if done else None


def internet():
    """blocked only if every target clearly failed to connect. Unknown is never blocked."""
    with ThreadPoolExecutor(len(settings.INTERNET_TARGETS) or 1) as pool:
        codes = list(pool.map(_curl, settings.INTERNET_TARGETS))
    return "blocked" if codes and all(code in NO_CONNECTION for code in codes) else "open"


def connections():
    """How many connectors this Sprite may use. 0 if the list can't be reached, -1 if it can't be read."""
    try:
        with urllib.request.urlopen(settings.GATEWAY_URL, timeout=settings.COMMAND_TIMEOUT_S) as r:
            body = r.read()
    except (urllib.error.HTTPError, http.client.HTTPException):     # reached, but the answer is no good
        return -1
    except OSError:
        return 0
    try:
        found = json.loads(body)["connections"]
    except (ValueError, KeyError, TypeError):
        return -1
    return len(found) if isinstance(found, list) else -1


def postgres_version():
    """17.12, from the server's "17.12 (Ubuntu 17.12-1.pgdg26.04+1)"."""
    answer = _ask("SHOW server_version")
    return answer.split()[0] if answer else None


def health():
    """Every question at once, so one slow answer can't make /health slow."""
    with ThreadPoolExecutor(5) as pool:
        left, up, version = pool.submit(leftovers), pool.submit(pg.ready), pool.submit(postgres_version)
        offline, links = pool.submit(internet), pool.submit(connections)
        return {"instance": INSTANCE, "dirty": os.path.exists(settings.MARKER), "leftovers": left.result(),
                "postgres": up.result(), "postgres_version": version.result(), "memos_version": MEMOS_VERSION,
                "internet": offline.result(), "connections": links.result(), "code": CODE}


FILES = ("memos.dump", "files.tar.gz", "manifest.json")
BUSY = "busy"                  # receive()'s answer when an attempt started while the file arrived


def receive(name, stream, length, sha256):
    """Keeps NAME only if all LENGTH bytes arrived and their SHA-256 is SHA256: {"bytes", "sha256"}, else None, or
    BUSY if an attempt is running. A file that fails leaves nothing behind, and an earlier good copy stays."""
    os.makedirs(settings.BENCH_FILES, exist_ok=True)
    fd, part = tempfile.mkstemp(dir=settings.BENCH_FILES, prefix=".part-")
    h, left = hashlib.sha256(), length
    try:
        with os.fdopen(fd, "wb") as f:
            while left:
                block = stream.read(min(left, 1 << 20))
                if not block:
                    break                         # the caller hung up early
                f.write(block)
                h.update(block)
                left -= len(block)
        if left or h.hexdigest() != sha256.lower():
            return None
        with _attempts:                           # an attempt may have started while the file arrived
            if _running():
                return BUSY
            os.replace(part, os.path.join(settings.BENCH_FILES, name))
        return {"bytes": length, "sha256": h.hexdigest()}
    finally:
        if os.path.exists(part):
            os.unlink(part)


ATTEMPTS = {}                  # attempt_id: its answer, for as long as this service runs
_attempts = threading.Lock()


def _running():
    return any(a["state"] == "running" for a in ATTEMPTS.values())


def start_attempt(chosen):
    """The new attempt's ID, or None if one is running or a file is missing. CHOSEN is its recipe."""
    with _attempts:
        if _running() or not all(os.path.exists(os.path.join(settings.BENCH_FILES, name)) for name in FILES):
            return None
        attempt_id = f"a{len(ATTEMPTS) + 1}"
        ATTEMPTS[attempt_id] = {"attempt_id": attempt_id, "state": "running", "step": "start"}
    threading.Thread(target=_attempt, args=(attempt_id, chosen), daemon=True).start()
    return attempt_id


def _attempt(attempt_id, chosen):
    with settings.Awake():                    # background work alone doesn't keep a Sprite awake
        try:
            with open(os.path.join(settings.BENCH_FILES, "manifest.json")) as f:
                result = attempt.run(json.load(f), chosen)
        except Exception as e:                # whatever happens, the attempt ends, and never as a pass
            result = {"state": "error", "step": "start", "checks": [], "log": f"{type(e).__name__}: {e}"[-2000:]}
    with _attempts:
        ATTEMPTS[attempt_id] = {"attempt_id": attempt_id, **result}


class Handler(BaseHTTPRequestHandler):
    timeout = settings.REQUEST_TIMEOUT_S

    def do_GET(self):
        if self._public():
            return
        if self.path == "/health":
            self._send(200, json.dumps(health()).encode(), "application/json")
        elif self.path.startswith("/attempts/") and self.path[len("/attempts/"):] in ATTEMPTS:
            with _attempts:
                answer = json.dumps(ATTEMPTS[self.path[len("/attempts/"):]]).encode()
            self._send(200, answer, "application/json")
        else:
            self._send(404)

    def do_POST(self):
        if self._public():
            return
        if self.path == "/dirty":
            open(settings.MARKER, "w").close()
            self._send(204)
        elif self.path == "/attempts":
            try:
                request = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
            except ValueError:
                request = None
            if not isinstance(request, dict):
                return self._send(400)
            chosen = request.get("recipe", recipe.DEFAULT)          # a body of {} is the default, as before slice 4
            try:
                recipe.validate(chosen, {})
            except recipe.RecipeRefused:
                return self._send(400)
            attempt_id = start_attempt(chosen)
            if attempt_id is None:
                return self._send(409)
            self._send(202, json.dumps({"attempt_id": attempt_id}).encode(), "application/json")
        else:
            self._send(404)

    def do_PUT(self):
        if self._public():
            return
        name = self.path[len("/files/"):] if self.path.startswith("/files/") else None
        if name not in FILES:
            return self._send(404)
        sha256, length = self.headers.get("X-Sha256"), self.headers.get("Content-Length", "")
        if not sha256 or not length.isdigit():
            return self._send(400)
        if int(length) > settings.MAX_FILE_BYTES:
            return self._send(413)
        if _running():
            return self._send(409)                # the attempt is reading the files
        try:
            kept = receive(name, self.rfile, int(length), sha256)
        except OSError:
            self.close_connection = True
            return
        if kept is BUSY:
            return self._send(409)                # the body was all read, so the connection is in order
        if kept is None:
            self.close_connection = True          # the body may not all have been read
            return self._send(422)
        self._send(201, json.dumps(kept).encode(), "application/json")

    def _public(self):
        """Fly adds this header to requests from the internet. Only the agent may call the bench."""
        if "x-sprite-public-internet" in self.headers:
            self._send(403)
            return True
        return False

    def _send(self, status, body=b"", kind="text/plain"):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def serve(port):
    global MEMOS_VERSION
    MEMOS_VERSION = memos.version()        # before anything is counted
    ThreadingHTTPServer((settings.LISTEN_HOST, port), Handler).serve_forever()


if __name__ == "__main__":
    sys.exit(serve(settings.BENCH_PORT))
