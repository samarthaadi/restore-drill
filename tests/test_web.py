import datetime as dt
import os
import subprocess
import sys
import time
import unittest
from unittest import mock

from agent import ledger, web
from common import settings
from tests import helpers


class Page(unittest.TestCase):
    def setUp(self):
        helpers.use(self, {"RD_BASE": helpers.workdir(self)})
        self.url = f"http://127.0.0.1:{helpers.serve(self, web.handler('public')).server_port}"

    def test_no_runs(self):
        status, body = helpers.get(self.url + "/")
        self.assertEqual(status, 200)
        self.assertIn("Nothing has been tested yet.", body.decode())

    def test_page_shows_the_newest_wipe_check(self):
        run = record(error="Traceback at 10.0.0.5")
        run["attempts"][0]["wipe"]["instance"] = "9f2c41d07a1b"
        ledger.save(run)
        with mock.patch.object(settings, "now", return_value=NOW):
            body = helpers.get(self.url + "/")[1].decode()
        self.assertTrue(body.startswith("Test machine wiped 5 seconds ago. Marker gone."), body)
        for secret in ("9f2c41d07a1b", "Traceback", "10.0.0.5", run["run_id"]):
            self.assertNotIn(secret, body)

    def test_healthz(self):
        self.assertEqual(helpers.get(self.url + "/healthz"), (200, b"ok\n"))

    def test_other_paths(self):
        for path in ("/api/state", "/runs", "/index.html", "/healthz/x"):
            self.assertEqual(helpers.get(self.url + path)[0], 404, path)

    def test_only_get(self):
        for method in ("POST", "PUT", "DELETE", "HEAD", "PATCH", "BREW"):
            for path in ("/", "/healthz", "/nothing"):
                status, body = helpers.request(method, self.url + path)
                self.assertEqual(status, 405, (method, path))
                self.assertEqual(body, b"" if method == "HEAD" else b"Only GET is allowed here.\n")

    def test_silent_client(self):
        with mock.patch.object(settings, "REQUEST_TIMEOUT_S", 0.5):
            port = helpers.serve(self, web.handler("public")).server_port
        self.assertTrue(helpers.closed_on_silence(port))


def record(**change):
    run = {"format": 1, "run_id": "2027-01-01T050002Z", "kind": "wipe_check", "state": "done",
           "started_at": "2027-01-01T05:00:02Z", "finished_at": "2027-01-01T05:00:09Z",
           "verdict": None, "reason": "ok", "planted": None,
           "attempts": [{"wipe": {"new_instance": True, "marker_gone": True, "leftovers": 0, "seconds": 3.1},
                         "isolation": {"internet": "blocked", "connections": 0}}]}
    run.update(change)
    return run


NOW = dt.datetime(2027, 1, 1, 5, 0, 14, tzinfo=dt.timezone.utc)


class Text(unittest.TestCase):
    def test_success(self):
        self.assertEqual(web.public_text(record(), NOW),
                         "Test machine wiped 5 seconds ago. Marker gone. New start. No internet. No connections. "
                         "Took 3.1 seconds.\n")

    def test_every_sentence_from_the_record(self):
        run = record()
        run["attempts"][0]["wipe"].update(seconds=7.0)
        text = web.public_text(run, NOW + dt.timedelta(seconds=60))
        self.assertIn("wiped 65 seconds ago", text)
        self.assertIn("Took 7.0 seconds.", text)

    def test_wipe_not_proven(self):
        run = record(verdict="not_tested", reason="wipe_not_proven")
        run["attempts"][0]["wipe"] = None
        text = web.public_text(run, NOW)
        self.assertIn("The wipe could not be proven.", text)
        self.assertNotIn("wiped", text)

    def test_not_offline(self):
        for isolation, words in (({"internet": "open", "connections": 0}, "It could reach the internet."),
                                 ({"internet": "blocked", "connections": 1}, "It had 1 connection.")):
            run = record(verdict="not_tested", reason="bench_not_isolated")
            run["attempts"][0]["isolation"] = isolation
            text = web.public_text(run, NOW)
            self.assertIn("The test machine was not offline, so nothing was tested on it.", text)
            self.assertIn(words, text)

    def test_offline_unknown(self):
        unknown = "Whether the test machine was offline could not be checked, so nothing was tested on it."
        for isolation in ({"internet": "blocked", "connections": -1}, None):
            run = record(verdict="not_tested", reason="bench_not_isolated")
            run["attempts"][0]["isolation"] = isolation
            text = web.public_text(run, NOW)
            self.assertIn(unknown, text, isolation)
            self.assertNotIn("could reach the internet", text)
            self.assertNotIn("No connections", text)

    def assert_not_success(self, run, words):
        text = web.public_text(run, NOW)
        self.assertIn(words, text)
        self.assertNotRegex(text, r"Took [0-9.]+ seconds\.\n$")          # the success text ends like this

    def test_wipe_data_but_not_proven(self):
        self.assert_not_success(record(verdict="not_tested", reason="wipe_not_proven"), "The wipe could not be proven.")

    def test_ok_but_a_fact_missing(self):
        run = record()
        run["attempts"][0]["isolation"] = None
        self.assert_not_success(run, "could not be checked")
        run = record()
        run["attempts"][0]["wipe"]["marker_gone"] = False
        self.assert_not_success(run, "The wipe could not be proven.")

    def test_unknown_reason(self):
        self.assert_not_success(record(reason="something_new"), "The last check did not pass.")

    def test_planted(self):
        run = record(verdict="not_tested", reason="wipe_not_proven", planted="no_wipe")
        run["attempts"][0]["wipe"] = None
        text = web.public_text(run, NOW)
        self.assertTrue(text.startswith("Planted by us for the demo: the wipe was skipped on purpose."), text)
        self.assertIn("The wipe could not be proven.", text)

    def test_any_planted_run_is_labelled(self):
        text = web.public_text(record(planted="something_else"), NOW)
        self.assertTrue(text.startswith("Planted by us for the demo."), text)

    def test_stopped_halfway(self):
        run = record(verdict="not_tested", reason="interrupted")
        run["attempts"][0]["isolation"] = None
        text = web.public_text(run, NOW)
        self.assertIn("The last check stopped before it finished.", text)
        self.assertNotIn("internet", text)
        self.assertNotIn("connection", text)

    def test_nothing_leaks(self):
        secrets = ["9f2c41d07a1b", "4be01c77d2aa", "checkpoint-v7", "Traceback", "10.0.0.5", "no_wipe"]
        for reason in ("ok", "wipe_not_proven", "interrupted", "Traceback at 10.0.0.5"):
            run = record(reason=reason, planted="no_wipe", checkpoint="checkpoint-v7", error="Traceback at 10.0.0.5")
            run["attempts"][0]["wipe"].update(instance="9f2c41d07a1b", new="4be01c77d2aa", detail="10.0.0.5")
            run["attempts"][0]["isolation"].update(address="10.0.0.5")
            run["attempts"][0]["error"] = "Traceback (most recent call last)"
            text = web.public_text(run, NOW)
            for secret in secrets:
                self.assertNotIn(secret, text, reason)

    def test_odd_record(self):
        for change in ({"finished_at": None}, {"attempts": "x"}, {"attempts": [None]}, {"finished_at": "yesterday"}):
            self.assertEqual(web.public_text(record(**change), NOW), "The last result could not be read.\n", change)


class Command(unittest.TestCase):
    def run_web(self, *args):
        env = {k: v for k, v in os.environ.items() if not k.startswith("RD_")}
        env |= {"RD_BASE": helpers.workdir(self), "RD_LISTEN_HOST": "127.0.0.1"}
        proc = subprocess.Popen([sys.executable, "-m", "agent.web", *args], cwd=helpers.ROOT, env=env,
                                stderr=subprocess.DEVNULL)
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        return proc

    def test_public(self):
        port = helpers.free_port()
        self.run_web("public", str(port))
        for _ in range(100):
            try:
                self.assertEqual(helpers.get(f"http://127.0.0.1:{port}/")[0], 200)
                return
            except OSError:
                time.sleep(0.05)
        self.fail("the page did not start")

    def test_only_public_for_now(self):
        self.assertNotEqual(self.run_web("owner", str(helpers.free_port())).wait(5), 0)
