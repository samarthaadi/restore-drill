import json
import os
import re
import shutil
import time
import unittest
from unittest import mock

from bench import service
from common import settings
from tests import helpers

FIELDS = {"instance", "dirty", "leftovers", "postgres", "postgres_version", "memos_version",
          "internet", "connections", "code"}


class Service(unittest.TestCase):
    def setUp(self):
        self.env = helpers.clean_bench(self)
        self.bench = helpers.Service(self, self.env)

    def test_health(self):
        status, body = self.bench.start()
        self.assertEqual(status, 200)
        self.assertEqual(set(json.loads(body)), FIELDS)

    def test_code(self):
        root = helpers.workdir(self)
        for folder in ("common", "bench"):
            shutil.copytree(os.path.join(helpers.ROOT, folder), os.path.join(root, folder),
                            ignore=shutil.ignore_patterns("__pycache__"))
        codes = []
        for change in (None, None, "x = 1"):
            if change:
                with open(os.path.join(root, "bench", "extra.py"), "w") as f:
                    f.write(change)
            bench = helpers.Service(self, self.env, root)
            codes.append(json.loads(bench.start()[1])["code"])
            bench.stop()
        self.assertRegex(codes[0], re.compile("^[0-9a-f]{7}$"))
        self.assertEqual(codes[0], codes[1])
        self.assertNotEqual(codes[1], codes[2])

    def health(self):
        status, body = helpers.get(self.bench.url + "/health")
        self.assertEqual(status, 200)
        return json.loads(body)

    def test_instance(self):
        self.bench.start()
        first, second = self.health()["instance"], self.health()["instance"]
        self.assertRegex(first, re.compile("^[0-9a-f]{12}$"))
        self.assertEqual(first, second)
        self.bench.stop()
        self.bench.start()
        self.assertNotEqual(self.health()["instance"], first)

    def test_marker(self):
        self.bench.start()
        self.assertIs(self.health()["dirty"], False)
        self.assertEqual(helpers.request("POST", self.bench.url + "/dirty")[0], 204)
        self.assertIs(self.health()["dirty"], True)

    def test_postgres_up(self):
        self.bench.start()
        answer = self.health()
        self.assertEqual((answer["postgres"], answer["postgres_version"]), (True, "17.12"))

    def test_postgres_down(self):
        self.bench.start()
        for name in ("pg_isready", "psql"):
            helpers.fake(self.env["RD_PG_BIN"], name, "sleep 30")
        began = time.monotonic()
        answer = self.health()
        self.assertLess(time.monotonic() - began, 5)
        self.assertEqual((answer["postgres"], answer["postgres_version"], answer["leftovers"]), (False, None, -1))

    def test_clean_bench_answers(self):
        self.bench.start()
        answer = self.health()
        self.assertEqual({k: answer[k] for k in ("dirty", "leftovers", "postgres", "internet", "connections")},
                         {"dirty": False, "leftovers": 0, "postgres": True, "internet": "blocked", "connections": 0})

    def test_public_requests_refused(self):
        self.bench.start()
        for method, path in (("GET", "/health"), ("POST", "/dirty")):
            status, _ = helpers.request(method, self.bench.url + path, {"x-sprite-public-internet": "1"})
            self.assertEqual(status, 403, path)
        self.assertIs(self.health()["dirty"], False)

    def test_unknown_path(self):
        self.bench.start()
        for method, path in (("GET", "/nothing"), ("POST", "/health"), ("GET", "/dirty")):
            self.assertEqual(helpers.request(method, self.bench.url + path)[0], 404, path)

    def test_silent_client(self):
        self.bench.env["RD_REQUEST_TIMEOUT_S"] = "0.5"
        self.bench.start()
        self.assertTrue(helpers.closed_on_silence(int(self.env["RD_BENCH_PORT"])))

    def test_version_call_is_not_counted_as_memos(self):
        # Live, pgrep -x memos saw our own memos --version call, so a clean bench said leftovers 1.
        running = os.path.join(self.env["RD_BENCH_HOME"], "..", "memos-running")
        helpers.fake(self.env["RD_PG_BIN"], "memos", f"touch {running}; sleep 0.5; echo 'memos 26.11.3'; rm {running}")
        helpers.fake(self.env["RD_PG_BIN"], "pgrep", f"[ -e {running} ] && echo 4242 && exit 0; exit 1")
        self.bench.start()
        for _ in range(2):
            answer = self.health()
            self.assertEqual((answer["leftovers"], answer["memos_version"]), (0, "26.11.3"))


class Leftovers(unittest.TestCase):
    def setUp(self):
        self.env = helpers.clean_bench(self)
        helpers.use(self, self.env)

    def test_clean(self):
        self.assertEqual(service.leftovers(), 0)

    def test_restored_folder(self):
        os.mkdir(os.path.join(settings.BENCH_HOME, "restored-x"))
        self.assertEqual(service.leftovers(), 1)

    def test_extra_database(self):
        helpers.fake(settings.PG_BIN, "psql", 'case "$*" in *pg_database*) echo 1 ;; *) exit 2 ;; esac')
        self.assertEqual(service.leftovers(), 1)

    def test_running_memos(self):
        helpers.fake(os.path.dirname(settings.PGREP), "pgrep", '[ "$*" = "-x memos" ] && echo 4242')
        self.assertEqual(service.leftovers(), 1)

    def test_database_cannot_be_asked(self):
        helpers.fake(settings.PG_BIN, "psql", "exit 2")
        self.assertEqual(service.leftovers(), -1)

    def test_memos_cannot_be_counted(self):
        for body in ("exit 3", "sleep 10"):
            helpers.fake(os.path.dirname(settings.PGREP), "pgrep", body)
            with mock.patch.object(settings, "COMMAND_TIMEOUT_S", 0.5):
                self.assertEqual(service.leftovers(), -1, body)

    def test_home_cannot_be_read(self):
        os.rmdir(settings.BENCH_HOME)
        self.assertEqual(service.leftovers(), -1)

    def test_memos_version(self):
        self.assertEqual(service.memos_version(), "26.11.3")
        os.remove(settings.MEMOS)
        self.assertIsNone(service.memos_version())


class Internet(unittest.TestCase):
    def setUp(self):
        helpers.use(self, helpers.clean_bench(self))

    def curl(self, body):
        helpers.fake(os.path.dirname(settings.CURL), "curl", body)

    def test_blocked(self):
        # What Fly's deny-all rule gave live: no name for example.com (6), 1.1.1.1 cut in the TLS handshake (35).
        self.curl('for a; do url=$a; done; case "$url" in '
                  'https://example.com) exit 6 ;; https://1.1.1.1) exit 35 ;; esac; exit 99')
        self.assertEqual(service.internet(), "blocked")

    def test_one_target_answers(self):
        self.curl('for a; do url=$a; done; case "$url" in https://example.com) exit 6 ;; esac; exit 0')
        self.assertEqual(service.internet(), "open")

    def test_certificate_error(self):
        self.curl('for a; do url=$a; done; case "$url" in https://example.com) exit 6 ;; esac; exit 60')
        self.assertEqual(service.internet(), "open")

    def test_curl_missing(self):
        os.remove(settings.CURL)
        self.assertEqual(service.internet(), "open")

    def test_unknown_exit_code(self):
        self.curl('for a; do url=$a; done; case "$url" in https://example.com) exit 6 ;; esac; exit 99')
        self.assertEqual(service.internet(), "open")
    def test_slow_answer_is_open(self):
        # 28 is a timeout: a slow but open connection ends the same way, so it doesn't prove anything
        self.curl('for a; do url=$a; done; case "$url" in https://example.com) exit 6 ;; esac; exit 28')
        self.assertEqual(service.internet(), "open")


class Connections(unittest.TestCase):
    def setUp(self):
        helpers.use(self, helpers.clean_bench(self))

    def gateway(self, status=200, body=b"", cut=False):
        fixed = helpers.Fixed(self, status, body, cut)
        patcher = mock.patch.object(settings, "GATEWAY_URL", fixed.url + "/v1/gateway/list")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_none(self):
        self.gateway(body=json.dumps({"connections": [], "restricted": [], "available": []}).encode())
        self.assertEqual(service.connections(), 0)

    def test_one(self):
        self.gateway(body=json.dumps({"connections": [{"name": "box"}], "available": [{"name": "x"}]}).encode())
        self.assertEqual(service.connections(), 1)

    def test_no_answer(self):
        with mock.patch.object(settings, "GATEWAY_URL", f"http://127.0.0.1:{helpers.free_port()}/v1/gateway/list"):
            self.assertEqual(service.connections(), 0)

    def test_cut_off(self):
        self.gateway(body=b'{"connections": []', cut=True)
        self.assertEqual(service.connections(), -1)

    def test_unreadable(self):
        for status, body in ((200, b"<html>"), (200, b'{"available": []}'), (200, b'{"connections": "none"}'),
                             (200, b'[1]'), (500, b"")):
            self.gateway(status, body)
            self.assertEqual(service.connections(), -1, body)
