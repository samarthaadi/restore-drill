"""Shared set-up for the tests. Run as a script, it is a stand-in for sprite-env:

    python3 tests/helpers.py sprite-env WORKDIR ARGS...

It adds ARGS to WORKDIR/log, one JSON list per line. For "sprite restore ..." it does what WORKDIR/restore says:
ok (the default: tells the FakeBench at the address in WORKDIR/bench to restore), fail (exit 1) or hang.
Anything else exits with the number in WORKDIR/exit (0 if missing).
"""
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

HERE = os.path.abspath(__file__)
ROOT = os.path.dirname(os.path.dirname(HERE))


def workdir(test):
    """A temporary folder that is removed after the test."""
    path = tempfile.mkdtemp()
    test.addCleanup(shutil.rmtree, path, True)
    return path


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def fake(folder, name, body):
    """A stand-in command: a small sh script called NAME in FOLDER."""
    path = os.path.join(folder, name)
    with open(path, "w") as f:
        f.write("#!/bin/sh\n" + body + "\n")
    os.chmod(path, 0o755)
    return path


def get(url, timeout=5):
    return request("GET", url, timeout=timeout)


def request(method, url, headers=None, timeout=5):
    """(status, body) of any request, also for error answers."""
    try:
        with urllib.request.urlopen(urllib.request.Request(url, method=method, headers=headers or {}),
                                    timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def closed_on_silence(port, wait_s=3):
    """True if the server hangs up on a client that connects and says nothing."""
    with socket.create_connection(("127.0.0.1", port), timeout=wait_s) as s:
        try:
            return s.recv(1) == b""
        except TimeoutError:
            return False


def clean_bench(test):
    """RD_ settings and stand-in commands for a bench with nothing left over, Postgres up and no internet."""
    root = workdir(test)
    home, bin_ = os.path.join(root, "home"), os.path.join(root, "bin")
    os.makedirs(home)
    os.makedirs(bin_)
    fake(bin_, "pg_isready", "exit 0")
    fake(bin_, "psql", 'case "$*" in *server_version*) echo "17.12 (Ubuntu 17.12-1.pgdg26.04+1)" ;; '   # as live
                       '*pg_database*) echo 0 ;; *) exit 2 ;; esac')
    fake(bin_, "pgrep", "exit 1")
    fake(bin_, "curl", 'for a; do url=$a; done; case "$url" in *example.com) exit 6 ;; *) exit 35 ;; esac')
    fake(bin_, "memos", "echo 'memos 26.11.3'")
    return {"RD_LISTEN_HOST": "127.0.0.1", "RD_BENCH_PORT": str(free_port()),
            "RD_BENCH_HOME": home, "RD_MARKER": os.path.join(home, "rd-dirty"), "RD_PG_BIN": bin_,
            "RD_PGREP": os.path.join(bin_, "pgrep"), "RD_CURL": os.path.join(bin_, "curl"),
            "RD_MEMOS": os.path.join(bin_, "memos"),
            "RD_GATEWAY_URL": f"http://127.0.0.1:{free_port()}/v1/gateway/list"}    # nothing there: 0 connections


def use(test, env):
    """Sets these RD_ settings in this process too, for the length of the test."""
    from common import settings        # here, because the sprite-env stand-in runs without the project on its path
    for key, value in env.items():
        name = key[len("RD_"):]
        kind = type(getattr(settings, name))
        patcher = mock.patch.object(settings, name, value.split() if kind is list else kind(value))
        patcher.start()
        test.addCleanup(patcher.stop)


def serve(test, handler, port=0):
    """An HTTP server in a thread of this process, closed after the test."""
    server = ThreadingHTTPServer(("127.0.0.1", port), handler)
    threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
    test.addCleanup(server.server_close)
    test.addCleanup(server.shutdown)
    return server


class Quiet(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send(self, status, body=b"", cut=False):
        """cut: say the body is longer than it is, so the caller gets a cut-off answer."""
        self.send_response(status)
        self.send_header("Content-Length", str(len(body) + (100 if cut else 0)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except BrokenPipeError:                    # the caller stopped waiting, as it should
            pass


class Fixed:
    """A tiny HTTP server in this process that gives the same answer to every GET."""

    def __init__(self, test, status=200, body=b"", cut=False):
        class Handler(Quiet):
            def do_GET(self):
                self.send(status, body, cut)
                self.close_connection = True

        self.url = f"http://127.0.0.1:{serve(test, Handler).server_port}"


class FakeBench:
    """A bench that answers as told, in this process. POST /_restore is what the stand-in sprite-env calls.

    after_restore: fields the restore leaves as they were not meant to be (for example the old instance).
    script: answers, as changes to the state, given one per /health call after the restore, before the state.
    {"drop": True} in the script ends that call with no answer at all, {"cut": True} with a cut-off one.
    """

    def __init__(self, test, start=True):
        fake = self
        self.state = {"instance": "aaaaaaaaaaaa", "dirty": False, "leftovers": 0, "postgres": True,
                      "postgres_version": "17.12", "memos_version": "26.11.3", "internet": "blocked",
                      "connections": 0, "code": "abc1234"}
        self.marker_sticks, self.after_restore, self.script, self.restores = True, {}, [], 0
        self.hang_s = 0          # the next GET says nothing for this long, as a waking Sprite once did
        self.cut = 0             # this many next GETs get a cut-off answer
        self.cut_dirty = False   # POST /dirty gets a cut-off answer
        self.odd = []            # raw bodies given to the next GETs, before anything else

        class Handler(Quiet):
            def do_GET(self):
                hang, fake.hang_s = fake.hang_s, 0
                time.sleep(hang)
                if fake.odd:
                    self.send(200, fake.odd.pop(0).encode())
                    return
                answer = dict(fake.state, **fake.script.pop(0)) if fake.restores and fake.script else fake.state
                if answer.get("drop"):                     # the connection ends with no answer, as during a restart
                    self.close_connection = True
                    return
                cut, fake.cut = fake.cut > 0 or answer.get("cut"), max(fake.cut - 1, 0)
                self.close_connection = bool(cut)
                self.send(200, json.dumps(answer).encode(), cut)

            def do_POST(self):
                if self.path == "/dirty" and fake.marker_sticks:
                    fake.state["dirty"] = True
                if self.path == "/_restore":
                    fake.restores += 1
                    fake.state = {**fake.state, "instance": secrets.token_hex(6), "dirty": False, **fake.after_restore}
                if self.path == "/dirty" and fake.cut_dirty:
                    self.close_connection = True
                    self.send(200, b"{}", cut=True)
                    return
                self.send(204)

        self.test, self.handler, self.server = test, Handler, None
        self.port = free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        if start:
            self.start()

    def start(self):
        self.server = serve(self.test, self.handler, self.port)

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


class Service:
    """bench.service as its own process, with these RD_ settings."""

    def __init__(self, test, env, root=ROOT):
        self.root = root
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("RD_")} | env
        self.url = f"http://127.0.0.1:{env['RD_BENCH_PORT']}"
        self.proc = None
        test.addCleanup(self.stop)

    def start(self):
        self.proc = subprocess.Popen([sys.executable, "-m", "bench.service"], cwd=self.root, env=self.env,
                                     stderr=subprocess.DEVNULL)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and self.proc.poll() is None:
            try:
                return get(self.url + "/health")
            except OSError:
                time.sleep(0.05)
        raise AssertionError("the bench service did not start")

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            self.proc.wait(5)


def sprite_env(path):
    """The SPRITE_ENV setting for a stand-in that works in this folder."""
    return [sys.executable, HERE, "sprite-env", path]


def calls(path):
    """What the stand-in sprite-env was asked to do, in order."""
    try:
        with open(os.path.join(path, "log")) as f:
            return [json.loads(line) for line in f]
    except FileNotFoundError:
        return []


def _read(path, name, default):
    try:
        with open(os.path.join(path, name)) as f:
            return f.read().strip()
    except FileNotFoundError:
        return default


def _stand_in(path, args):
    with open(os.path.join(path, "log"), "a") as f:
        f.write(json.dumps(args) + "\n")
    if args[:2] != ["sprite", "restore"]:
        return int(_read(path, "exit", "0"))
    what = _read(path, "restore", "ok")
    if what == "hang":
        time.sleep(60)
    if what == "fail":
        print("status=404 checkpoint_not_found", file=sys.stderr)
        return 1
    request("POST", _read(path, "bench", "") + "/_restore")
    print('{"status": "restored"}')
    return 0


if __name__ == "__main__" and sys.argv[1] == "sprite-env":
    sys.exit(_stand_in(sys.argv[2], sys.argv[3:]))
