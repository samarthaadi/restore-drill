"""Shared set-up for the tests. Run as a script, it is a stand-in for sprite-env:

    python3 tests/helpers.py sprite-env WORKDIR ARGS...

It adds ARGS to WORKDIR/log, one JSON list per line. For "sprite restore ..." it does what WORKDIR/restore says:
ok (the default: tells the FakeBench at the address in WORKDIR/bench to restore), fail (exit 1) or hang.
Anything else exits with the number in WORKDIR/exit (0 if missing).
"""
import atexit
import base64
import email
import email.policy
import functools
import hashlib
import json
import os
import re
import secrets
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
import urllib.request
import zlib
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


def request(method, url, headers=None, timeout=5, data=None):
    """(status, body) of any request, also for error answers."""
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=data, method=method, headers=headers or {}),
                                    timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def chrome(url, env=None, timeout=60, budget=4000, flags=()):
    """The DOM of the page at URL once its script ran, from headless Chrome (RD_TEST_CHROME, found by tests/run.sh)
    with a fresh profile. ENV is added to Chrome's environment, for another time zone, say. On an error or a timeout,
    the Chrome started here is ended with its whole process group (never another Chrome), and the error ends with
    what it said last. BUDGET is how many milliseconds of the page's own time pass; FLAGS go to Chrome too."""
    profile = tempfile.mkdtemp()
    try:
        argv = [os.environ["RD_TEST_CHROME"], "--headless", "--dump-dom", f"--virtual-time-budget={budget}",
                f"--user-data-dir={profile}", "--no-first-run", "--no-default-browser-check", "--disable-gpu",
                "--blink-settings=preferredColorScheme=1"]              # light, whatever the computer's setting
        if os.geteuid() == 0:
            argv.append("--no-sandbox")                                  # Chrome refuses root otherwise
        p = subprocess.Popen(argv + list(flags) + [url], env={**os.environ, **(env or {})}, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True, start_new_session=True)     # its own process group
        try:
            out, err = p.communicate(timeout=timeout)
            if p.returncode == 0:
                return out
            failure = f"Chrome exited with {p.returncode}"
        except subprocess.TimeoutExpired:
            failure = f"Chrome took longer than {timeout} s"
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except ProcessLookupError:                                       # all of it had ended already
            pass
        err = p.communicate()[1]
        raise AssertionError(f"{failure}. It said last:\n{err[-2000:]}")
    finally:
        shutil.rmtree(profile, True)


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


class FakeTime:
    """Stands in for the time module where a module waits: the clock moves only when someone sleeps.
    on_sleep(seconds), if set, is called after each sleep."""

    def __init__(self):
        self.now, self.slept, self.on_sleep = 0.0, [], None

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds
        if self.on_sleep:
            self.on_sleep(seconds)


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


class SmallBox:
    """A small Box and the gateway list that points at it, in this process. use() points GATEWAY_URL here.

    script: forced answers, each a dict {"match": "text in the path", "status", "headers", "body"} or with
    "drop": True (the connection ends with no answer). The first one that matches a request is used up.
    lose_reply: this many next uploads are stored, then the connection ends with no answer.
    damage: this many next downloads have one byte changed.
    outage: called for every request to Box; a status it gives (500 is the sign-in being renewed) is the answer.
    refuse: "replace" and "rename" in it answer those with 403, as the "add only" rule would. As on Fly, a refused
    replace with a large body (over 64 KB) gets 502 instead, because it is refused before the body is read.
    """

    def __init__(self, test):
        box = self
        self.folders = {"0": {"name": "All Files", "parent": None}}
        self.files = {}
        self.ids = iter(range(1000, 10 ** 9))
        self.script, self.requests, self.lose_reply, self.damage = [], [], 0, 0
        self.outage, self.refuse = (lambda: None), set()

        class Handler(Quiet):
            def handle_one_request(self):
                try:
                    super().handle_one_request()
                except ConnectionError:            # the caller gave up: not our business
                    pass

            def do_GET(self):
                box.answer(self)

            do_POST = do_PUT = do_DELETE = do_GET

        self.url = f"http://127.0.0.1:{serve(test, Handler).server_port}"
        self.connections = [{"upstream_host": "api.example.com", "gateway_base_url": self.url + "/other"},
                            {"upstream_host": "api.box.com", "gateway_base_url": self.url + "/box"}]
        use(test, {"RD_GATEWAY_URL": self.url + "/v1/gateway/list"})

    # What the tests use to look inside
    def folder_named(self, *path):
        """The ID of the folder at this path from the root, or None."""
        folder = "0"
        for name in path:
            folder = next((i for i, f in self.folders.items()
                           if f["parent"] == folder and f["name"].lower() == name.lower()), None)
            if folder is None:
                return None
        return folder

    def names(self, folder_id):
        return [f["name"] for f in self.files.values() if f["parent"] == folder_id]

    def add_folder(self, name, parent):
        folder = str(next(self.ids))
        self.folders[folder] = {"name": name, "parent": parent}
        return folder

    def add_file(self, name, parent, data):
        file_id = str(next(self.ids))
        self.files[file_id] = {"name": name, "parent": parent, "data": data,
                               "sha1": hashlib.sha1(data).hexdigest(), "created_at": "2027-01-01T02:00:05-08:00"}
        return file_id

    # The server side
    def answer(self, h):
        body = h.rfile.read(int(h.headers.get("Content-Length") or 0))
        path, _, query = h.path.partition("?")
        self.requests.append((h.command, h.path, h.headers, body))       # headers: any case, as in HTTP
        h.close_connection = True
        for i, forced in enumerate(self.script):
            if forced.get("match", "") in h.path:
                del self.script[i]
                if not forced.get("drop"):
                    self._send(h, forced.get("status", 200), forced.get("body", b""), forced.get("headers"))
                return
        if path == "/v1/gateway/list":
            return self._json(h, 200, {"connections": self.connections, "restricted": [], "available": []})
        if not path.startswith("/box/"):
            return self._send(h, 404)
        status = self.outage()
        if status:
            return self._send(h, status, b"gateway error: :oauth_unreachable" if status == 500 else b"")
        route, params = path[len("/box"):], urllib.parse.parse_qs(query)
        parts = route.strip("/").split("/")
        if h.command == "POST" and route == "/2.0/folders":
            return self._make_folder(h, json.loads(body))
        if h.command == "GET" and parts[:2] == ["2.0", "folders"] and parts[3:] == ["items"]:
            return self._items(h, parts[2], params)
        if h.command == "POST" and route == "/upload/files/content":
            return self._upload(h, body)
        if h.command == "POST" and parts[:2] == ["upload", "files"] and parts[3:] == ["content"]:
            return self._replace(h, parts[2], body)
        if h.command == "PUT" and parts[:2] == ["2.0", "files"] and len(parts) == 3:
            return self._rename(h, parts[2], json.loads(body))
        if h.command == "GET" and parts[:2] == ["2.0", "files"] and parts[3:] == ["content"]:
            return self._download(h, parts[2])
        if h.command == "DELETE":
            return self._json(h, 403, {"type": "error", "status": 403, "code": "access_denied_insufficient_permissions"})
        return self._send(h, 404)

    def _send(self, h, status, body=b"", headers=None):
        h.send_response(status)
        for key, value in (headers or {}).items():
            h.send_header(key, value)
        h.send_header("Content-Length", str(len(body)))
        h.end_headers()
        h.wfile.write(body)

    def _json(self, h, status, obj):
        self._send(h, status, json.dumps(obj).encode(), {"Content-Type": "application/json"})

    def _conflict(self, h, conflicts):
        self._json(h, 409, {"type": "error", "status": 409, "code": "item_name_in_use",
                            "context_info": {"conflicts": conflicts}})

    def _same_name(self, name, parent):
        for kind, items in (("folder", self.folders), ("file", self.files)):
            for i, item in items.items():
                if item["parent"] == parent and item["name"].lower() == name.lower():     # Box ignores case
                    return kind, i
        return None, None

    def _entry(self, kind, i):
        item = (self.folders if kind == "folder" else self.files)[i]
        entry = {"type": kind, "id": i, "name": item["name"]}
        if kind == "file":
            entry.update(size=len(item["data"]), sha1=item["sha1"], created_at=item["created_at"])
        return entry

    def _make_folder(self, h, request):
        parent = request["parent"]["id"]
        if parent not in self.folders:
            return self._json(h, 404, {"type": "error", "status": 404, "code": "not_found"})
        kind, i = self._same_name(request["name"], parent)
        if kind:
            return self._conflict(h, [self._entry(kind, i)])         # a list, for folders
        self._json(h, 201, self._entry("folder", self.add_folder(request["name"], parent)))

    def _items(self, h, folder, params):
        if folder not in self.folders:
            return self._json(h, 404, {"type": "error", "status": 404, "code": "not_found"})
        entries = [self._entry("folder", i) for i, f in self.folders.items() if f["parent"] == folder]
        entries += [self._entry("file", i) for i, f in self.files.items() if f["parent"] == folder]
        limit, offset = int(params.get("limit", ["100"])[0]), int(params.get("offset", ["0"])[0])
        self._json(h, 200, {"total_count": len(entries), "entries": entries[offset:offset + min(limit, 1000)],
                            "offset": offset, "limit": limit})

    def _parts(self, h, body):
        """(attributes, data) of a multipart upload, or None after answering a bad one."""
        message = email.message_from_bytes(b"Content-Type: " + h.headers["Content-Type"].encode() + b"\r\n\r\n" + body,
                                           policy=email.policy.HTTP)
        parts = [(p.get_param("name", header="content-disposition"), p.get_payload(decode=True))
                 for p in message.iter_parts()]
        if [name for name, _ in parts] != ["attributes", "file"]:
            self._json(h, 400, {"type": "error", "status": 400, "code": "bad_request",
                                "message": "attributes must come before file"})
            return None
        if h.headers.get("Content-MD5") != hashlib.sha1(parts[1][1]).hexdigest():
            self._json(h, 412, {"type": "error", "status": 412, "code": "sha1_mismatch"})
            return None
        return json.loads(parts[0][1]), parts[1][1]

    def _refused(self, h, what):
        if what in self.refuse:
            self._json(h, 403, {"type": "error", "status": 403, "code": "access_denied_insufficient_permissions"})
            return True
        return False

    def _replace(self, h, file_id, body):
        if file_id not in self.files:
            return self._json(h, 404, {"type": "error", "status": 404, "code": "not_found"})
        if "replace" in self.refuse and len(body) > 64 * 1024:
            return self._json(h, 502, {"error": {"code": "internal_error"}})
        found = self._parts(h, body)
        if found and not self._refused(h, "replace"):
            self.files[file_id].update(data=found[1], sha1=hashlib.sha1(found[1]).hexdigest())
            self._json(h, 201, {"total_count": 1, "entries": [self._entry("file", file_id)]})

    def _rename(self, h, file_id, request):
        if file_id not in self.files:
            return self._json(h, 404, {"type": "error", "status": 404, "code": "not_found"})
        if not self._refused(h, "rename"):
            self.files[file_id]["name"] = request["name"]
            self._json(h, 200, self._entry("file", file_id))

    def _upload(self, h, body):
        found = self._parts(h, body)
        if not found:
            return
        attributes, data = found
        parent = attributes["parent"]["id"]
        kind, i = self._same_name(attributes["name"], parent)
        if kind:
            return self._conflict(h, self._entry(kind, i))           # one object, for files
        file_id = self.add_file(attributes["name"], parent, data)
        if self.lose_reply:
            self.lose_reply -= 1
            return                                                   # stored, but the answer is lost
        self._json(h, 201, {"total_count": 1, "entries": [self._entry("file", file_id)]})

    def _download(self, h, file_id):
        if file_id not in self.files:
            return self._json(h, 404, {"type": "error", "status": 404, "code": "not_found"})
        data = self.files[file_id]["data"]
        if self.damage:
            self.damage -= 1
            data = bytes([data[0] ^ 1]) + data[1:] if data else b"x"
        found = re.fullmatch(r"bytes=(\d+)-(\d+)", h.headers.get("Range", ""))
        if found:
            start, end = int(found[1]), int(found[2])
            return self._send(h, 206, data[start:end + 1],
                              {"Content-Range": f"bytes {start}-{min(end, len(data) - 1)}/{len(data)}"})
        self._send(h, 200, data)


def postgres(test):
    """Points PG_BIN at the throwaway Postgres that tests/run.sh started (PGHOST and PGPORT say where).
    Without it the test is skipped: run it through tests/run.sh."""
    if not os.environ.get("RD_TEST_PG_BIN"):
        raise unittest.SkipTest("needs the throwaway Postgres: run tests/run.sh")
    use(test, {"RD_PG_BIN": os.environ["RD_TEST_PG_BIN"]})


def sql(text, db="postgres", user="postgres"):
    """Runs SQL as the superuser of the throwaway Postgres and gives its output."""
    done = subprocess.run([os.path.join(os.environ["RD_TEST_PG_BIN"], "psql"), "-X", "-q", "-At", "-v", "ON_ERROR_STOP=1",
                           "-U", user, "-d", db], input=text, capture_output=True, text=True, timeout=60)
    if done.returncode:
        raise AssertionError(done.stderr)
    return done.stdout


def fresh_db(test, template="template0"):
    """A new database owned by memos, dropped after the test."""
    postgres(test)
    name = "rd_test_" + secrets.token_hex(4)
    sql(f"CREATE DATABASE {name} OWNER memos TEMPLATE {template}")
    test.addCleanup(sql, f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
    return name


def restore(db, path):
    """pg_restore as the plan says, straight from the tools: for tests that check a dump."""
    subprocess.run([os.path.join(os.environ["RD_TEST_PG_BIN"], "pg_restore"), "--exit-on-error", "--no-owner",
                    "--no-acl", "--no-password", "-U", "memos", "-d", db, path], check=True, capture_output=True)


SECRET_WORD = "heliotrope-ledger"      # in one note; must never appear outside the app, the bench and Box
TOKEN = "memos_pat_" + "5eed" * 8
_seeded = {}


def png(n):
    """A small, real PNG that is different for each n."""
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    rows = b"".join(b"\0" + bytes([(n * 37 + x * y) % 256 for x in range(3 * 8)]) for y in range(8))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 8, 8, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


def memos_call(url, method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(url + path, data=data, method=method,
                                     headers={"Authorization": "Bearer " + TOKEN, "Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=10) as r:
        return json.loads(r.read() or b"{}")


def _seed():
    """Once per test run: a database and data folder filled by the real Memos. 12 notes, 3 with a photo,
    one comment, one note holding SECRET_WORD."""
    from common import memos, settings
    db, data_dir = "rd_seed_" + secrets.token_hex(4), tempfile.mkdtemp()
    sql(f"CREATE DATABASE {db} OWNER memos TEMPLATE template0")
    with mock.patch.object(settings, "MEMOS", os.environ["RD_TEST_MEMOS"]):
        copy = memos.start(db, data_dir, free_port())
    try:
        memos_call(copy.url, "POST", "/api/users", {"username": "owner", "password": "pw-" + secrets.token_hex(8),
                                                    "displayName": "Owner"})
        token = json.dumps({"tokens": [{"tokenId": "test", "tokenHash": hashlib.sha256(TOKEN.encode()).hexdigest(),
                                        "description": "tests"}]})
        sql(f"INSERT INTO user_setting (user_id, key, value) VALUES (1, 'PERSONAL_ACCESS_TOKENS', '{token}')", db)
        photos = [memos_call(copy.url, "POST", "/api/attachments",
                             {"filename": f"photo-{n}.png", "type": "image/png",
                              "content": base64.b64encode(png(n)).decode()})["name"] for n in range(3)]
        notes = []
        for n in range(12):
            body = {"content": f"note {n}" + (f" {SECRET_WORD}" if n == 5 else ""), "visibility": "PRIVATE",
                    "createTime": f"2026-12-{10 + n:02d}T10:00:00Z"}
            if n < 3:
                body["attachments"] = [{"name": photos[n]}]
            notes.append(memos_call(copy.url, "POST", "/api/memos", body)["name"])
        memos_call(copy.url, "POST", "/api/memos", {"content": "a comment", "visibility": "PRIVATE"})
        sql("INSERT INTO memo_relation (memo_id, related_memo_id, type) "        # a comment on the first note
            "SELECT (SELECT id FROM memo WHERE content = 'a comment'), (SELECT id FROM memo WHERE content = 'note 0'), "
            "'COMMENT'", db)
    finally:
        memos.stop(copy)
    sql(f"ALTER DATABASE {db} IS_TEMPLATE true")         # a template doesn't count as a bench's leftover
    atexit.register(shutil.rmtree, data_dir, True)
    atexit.register(sql, f"ALTER DATABASE {db} IS_TEMPLATE false; DROP DATABASE IF EXISTS {db} WITH (FORCE)")
    return db, data_dir


def memos_db(test):
    """A copy of the seeded Memos for this test: (database, data folder), both removed afterwards."""
    postgres(test)
    if not _seeded:
        _seeded["db"], _seeded["data_dir"] = _seed()
    data_dir = os.path.join(workdir(test), "memos-data")
    shutil.copytree(_seeded["data_dir"], data_dir)
    return fresh_db(test, template=_seeded["db"]), data_dir


class LocalBench:
    """bench.service as its own process, with the real Postgres, and a stand-in sprite-env (sprite_env(dir))
    whose restore stops it, clears its folders, marker and restored databases, and starts it again."""

    def __init__(self, test):
        postgres(test)
        self.test, self.dir = test, workdir(test)
        self.env = clean_bench(test)
        home = self.env["RD_BENCH_HOME"]
        self.env |= {"RD_PG_BIN": os.environ["RD_TEST_PG_BIN"], "RD_BENCH_FILES": os.path.join(home, "rd-incoming"),
                     "RD_SPRITE_ENV": "true", "RD_MEMOS": os.environ["RD_TEST_MEMOS"],      # the app opens (slice 8)
                     "RD_BENCH_MEMOS_PORT": str(free_port())}
        self.service = Service(test, self.env)
        self.url, self.restores = self.service.url, 0
        bench = self

        class Control(Quiet):
            def do_POST(self):
                bench.reset()
                self.send(204)

        with open(os.path.join(self.dir, "bench"), "w") as f:
            f.write(f"http://127.0.0.1:{serve(test, Control).server_port}")
        self.reset()

    def reset(self):
        """What a real wipe does to the bench: everything it made is gone, and it starts again."""
        self.service.stop()
        home = self.env["RD_BENCH_HOME"]
        for name in os.listdir(home):
            path = os.path.join(home, name)
            shutil.rmtree(path) if os.path.isdir(path) else os.unlink(path)
        for db in sql("SELECT datname FROM pg_database WHERE datname LIKE 'restored\\_%'").split():
            sql(f"DROP DATABASE {db} WITH (FORCE)")
        self.service.start()
        self.restores += 1

    def files(self):
        """The files the bench holds."""
        files = self.env["RD_BENCH_FILES"]
        return sorted(os.listdir(files)) if os.path.isdir(files) else []


DEFAULT_RECIPE = {"format": 1, "postgres_major": 17, "origin": "default",
                  "steps": [{"type": "restore_db"}, {"type": "unpack_files"}]}      # as contracts-data says
OWNER_PASSWORD = "owner-pw-" + secrets.token_hex(6)


@functools.cache
def _password_hash():
    """Once per test run: Memos's hash of OWNER_PASSWORD, made by the real Memos on a scratch database."""
    from common import memos, settings
    db, data_dir = "rd_pw_" + secrets.token_hex(4), tempfile.mkdtemp()
    sql(f"CREATE DATABASE {db} OWNER memos TEMPLATE template0")
    with mock.patch.object(settings, "MEMOS", os.environ["RD_TEST_MEMOS"]):
        copy = memos.start(db, data_dir, free_port())
    try:
        request("POST", copy.url + "/api/users", {"Content-Type": "application/json"},
                data=json.dumps({"username": "x", "password": OWNER_PASSWORD, "displayName": "X"}).encode())
    finally:
        memos.stop(copy)
    found = sql("SELECT password_hash FROM \"user\"", db).strip()
    sql(f"DROP DATABASE {db} WITH (FORCE)")
    shutil.rmtree(data_dir, True)
    return found


def point_photos(db, data_dir):
    """Photo references as on demo-app: the full path into the live folder DATA_DIR."""
    sql(f"UPDATE attachment SET reference = '{data_dir}/assets/' || substring(reference from '[^/]+$')", db)


class LiveApp:
    """The live notes app of demo-app, in this process: a copy of the seeded Memos whose photo references point into
    its own data folder (as on demo-app), the owner's password OWNER_PASSWORD, a Memos serving it, and RD_ settings
    for all of it. SPRITE_ENV is a stand-in whose "services stop|start http" stop and start that Memos, as told:

    stop_delay: seconds between "stop" and Memos going away (the command itself returns at once, as live);
                None: it never goes away. stop_fails: "stop" exits 1 and does nothing.
    start: "ok"; "fail" (exits 1, nothing starts); "dead" (exits 0, but Memos never answers);
           "fail once" and "dead once" (that, then "ok").
    """

    def __init__(self, test):
        self.test = test
        self.db, self.data = memos_db(test)
        point_photos(self.db, self.data)
        sql(f"UPDATE \"user\" SET password_hash = '{_password_hash()}' WHERE username = 'owner'", self.db)
        self.dir, self.port = workdir(test), free_port()
        self.url, self.copy = f"http://127.0.0.1:{self.port}", None
        self.stop_delay, self.stop_fails, self.start_mode, self.asked = 0.0, False, "ok", []
        live = self

        class Control(Quiet):
            def do_POST(self):
                _, _, what, name = self.path.split("/")
                live.asked.append((what, name))
                self.send(204 if name == "http" and live.service(what) else 500)

        with open(os.path.join(self.dir, "app"), "w") as f:
            f.write(f"http://127.0.0.1:{serve(test, Control).server_port}")
        binary = os.path.join(self.dir, "memos")       # its own path, so the Memos of other tests don't count as it
        os.symlink(os.environ["RD_TEST_MEMOS"], binary)
        use(test, {"RD_MEMOS_DB": self.db, "RD_MEMOS_DATA": self.data, "RD_MEMOS_URL": self.url, "RD_MEMOS": binary})
        patcher = mock.patch("common.settings.SPRITE_ENV", sprite_env(self.dir))
        patcher.start()
        test.addCleanup(patcher.stop)
        test.addCleanup(self.stop_now)
        self.start_now()

    def service(self, what):
        """What the stand-in's "services WHAT http" does. True if it exits 0."""
        if what == "stop":
            if self.stop_fails:
                return False
            if self.stop_delay is not None:
                timer = threading.Timer(self.stop_delay, self.stop_now)
                timer.daemon = True
                timer.start()
            return True
        mode = self.start_mode
        if mode.endswith(" once"):
            self.start_mode, mode = "ok", mode[:-len(" once")]
        if mode == "fail":
            return False
        if mode == "ok" and not self.answering():
            self.start_now()
        return True

    def start_now(self):
        from common import memos
        self.stop_now()
        self.copy = memos.start(self.db, self.data, self.port)

    def stop_now(self):
        from common import memos
        if self.copy:
            memos.stop(self.copy)

    def answering(self):
        try:
            return get(self.url + "/healthz", timeout=2)[0] == 200
        except OSError:
            return False

    def sign_in(self, password=OWNER_PASSWORD):
        """The status of signing in as owner."""
        return request("POST", self.url + "/api/auth/signin", {"Content-Type": "application/json"},
                       data=json.dumps({"passwordCredentials": {"username": "owner", "password": password}}).encode())[0]

    def calls(self):
        return calls(self.dir)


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
    if args[:1] == ["services"] and len(args) == 3:         # services stop|start NAME: the LiveApp in WORKDIR/app
        return 0 if request("POST", f"{_read(path, 'app', '')}/_services/{args[1]}/{args[2]}")[0] == 204 else 1
    if args[:2] != ["sprite", "restore"]:
        return int(_read(path, "exit", "0"))
    what = _read(path, "restore", "ok")
    if what == "fail once":
        with open(os.path.join(path, "restore"), "w") as f:
            f.write("ok")
        what = "fail"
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
