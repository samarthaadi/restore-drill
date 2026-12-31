import datetime as dt
import json
import os
import subprocess
import sys
import time
import unittest
from unittest import mock

from agent import ledger, web
from common import settings
from tests import helpers

NOW = dt.datetime(2027, 1, 1, 5, 0, 49, tzinfo=dt.timezone.utc)
FIELDS = {"headline", "verdict", "reason", "kind", "started_at", "finished_at", "planted", "recover_seconds",
          "last_proven_at", "loss_text", "checks", "findings", "explanation", "stages", "notes_expected",
          "notes_restored", "photos_expected", "photos_opened", "usual_checks", "investigation", "nights",
          "next_run_at", "overdue", "report_saved"}                       # the contract's list, and nothing else
SECRETS = ("owner", "10.0.0.5", "sprite.internal", "conn_", "heliotrope-ledger", "memos.dump", "restored-5f0c9a1e",
           "9f2c41d07a1b", "Traceback", "2027-01-01T050002Z", "a1b2c3d", "note text", "@example.com")


def check(id, status, **extra):
    return {"id": id, "label": f"label for {id}", "status": status, "detail": "", "expected": None, "actual": None,
            **extra}


def record(**change):
    """A finished, recoverable drill as night.py saves it."""
    run = {"format": 1, "run_id": "2027-01-01T050002Z", "kind": "manual", "state": "done", "stage": "report",
           "started_at": "2027-01-01T05:00:02Z", "finished_at": "2027-01-01T05:00:49Z",
           "verdict": "recoverable", "reason": "ok", "headline": "Recoverable. Photos not opened.",
           "backup_id": "2027-01-01T020003Z", "planted": None,
           "attempts": [{"backup_id": "2027-01-01T020003Z", "recipe_origin": "default",
                         "wipe": {"new_instance": True, "marker_gone": True, "leftovers": 0, "seconds": 3.1},
                         "isolation": {"internet": "blocked", "connections": 0},
                         "checks": [check("arrived", "pass"), check("same_file", "pass"), check("restores", "pass"),
                                    check("counts", "pass", detail="13 of 13 tables match"),
                                    check("app_opens", "not_checked"), check("photo_files", "not_checked"),
                                    check("photos_open", "not_checked"), check("looks_like_last_proven", "not_checked")],
                         "timings": {"download_s": 0.5, "restore_db_s": 0.4, "unpack_files_s": 0.1, "checks_s": 0.6},
                         "facts": {"expected": {"notes": 240, "photos": 20}, "restored": {"notes": 240, "photos": 20}}}],
           "last_proven": {"backup_id": "2027-01-01T020003Z", "taken_at": "2027-01-01T02:00:03Z", "tried_tonight": True},
           "recover_seconds": 1.6}
    run.update(change)
    return run


def leaky():
    """A record with private things in every place they could hide."""
    run = record(error="Traceback at 10.0.0.5", account="owner", checkpoint="v7", reason="ok", planted="no_wipe")
    attempt = run["attempts"][0]
    attempt["data_dir"] = "/home/sprite/restored-5f0c9a1e"
    attempt["wipe"]["instance"] = "9f2c41d07a1b"
    attempt["checks"][2].update(detail="CONTEXT: COPY memo: note text heliotrope-ledger", label="owner@example.com")
    attempt["checks"].append(check("conn_box", "pass", label="http://sprite.internal/conn_box"))
    attempt["timings"]["sprite.internal"] = 1
    attempt["facts"]["expected"]["owner"] = "heliotrope-ledger"
    run["last_proven"]["backup_id"] = "memos.dump"
    run["headline"] = "Traceback at 10.0.0.5 heliotrope-ledger"
    return run


class View(unittest.TestCase):
    def test_success(self):
        view = web.public_view(record(), NOW)
        self.assertLessEqual(set(view), FIELDS)
        self.assertEqual(view["headline"], "Recoverable. Photos not opened.")
        self.assertEqual((view["verdict"], view["reason"], view["kind"]), ("recoverable", "ok", "manual"))
        self.assertEqual(view["loss_text"], "If the app broke now, you'd lose at most 4 hours.")    # 3 h 0 min 46 s
        self.assertEqual(view["last_proven_at"], "2027-01-01T02:00:03Z")
        self.assertEqual(view["recover_seconds"], 1.6)
        self.assertEqual([c["status"] for c in view["checks"]],
                         ["pass", "pass", "pass", "pass", "not_checked", "not_checked", "not_checked", "not_checked"])
        self.assertEqual(view["checks"][3], {"label": "Row counts match", "status": "pass"})
        self.assertEqual(view["stages"][0], {"name": "download", "seconds": 0.5})
        self.assertIn({"name": "wipe", "seconds": 3.1}, view["stages"])
        self.assertEqual((view["notes_expected"], view["notes_restored"], view["photos_expected"]), (240, 240, 20))
        self.assertIs(view["planted"], False)

    def test_only_allowed_fields_and_nothing_private(self):
        text = json.dumps(web.public_view(leaky(), NOW))
        self.assertLessEqual(set(json.loads(text)), FIELDS)
        for secret in SECRETS + ("no_wipe", "v7"):
            self.assertNotIn(secret, text)
        for check in json.loads(text)["checks"]:
            self.assertEqual(set(check), {"label", "status"})

    def test_no_runs(self):
        view = web.public_view(None, NOW)
        self.assertEqual(view["headline"], "Nothing has been tested yet.")
        self.assertLessEqual(set(view), FIELDS)

    def test_planted(self):
        self.assertIs(web.public_view(record(planted="cut_off"), NOW)["planted"], True)

    def test_odd_records(self):
        for change in ({"attempts": "x"}, {"attempts": [None]}, {"last_proven": "x"}, {"finished_at": None},
                       {"recover_seconds": float("nan")}, {"recover_seconds": True}, {"verdict": "great"},
                       {"kind": "<script>"}):
            view = web.public_view(record(**change), NOW)
            self.assertLessEqual(set(view), FIELDS, change)
            json.dumps(view, allow_nan=False)                     # always valid JSON
            self.assertNotIn("<script>", json.dumps(view))

    def test_not_recoverable(self):
        run = record(verdict="broken", reason="checksum_differs", attempts=[], recover_seconds=None)
        view = web.public_view(run, NOW)
        self.assertEqual(view["headline"], "Broken. The backup changed after it was made.")
        self.assertEqual(view["checks"], [])

    def test_no_last_proven(self):
        view = web.public_view(record(verdict="not_tested", reason="wipe_not_proven", last_proven=None), NOW)
        self.assertIsNone(view["last_proven_at"])
        self.assertEqual(view["loss_text"], "No backup has been proven yet.")

    def test_odd_check_statuses(self):
        run = record()
        run["attempts"][0]["checks"][2]["status"] = "<b>passed</b>"
        self.assertEqual(web.public_view(run, NOW)["checks"][2], {"label": "The database restores", "status": "error"})

    def test_the_loss_grows(self):
        run = record()
        early = web.public_view(run, NOW)["loss_text"]
        later = web.public_view(run, NOW + dt.timedelta(hours=2))["loss_text"]
        self.assertEqual((early, later), ("If the app broke now, you'd lose at most 4 hours.",
                                          "If the app broke now, you'd lose at most 6 hours."))


class Page(unittest.TestCase):
    def setUp(self):
        helpers.use(self, {"RD_BASE": helpers.workdir(self)})
        self.url = f"http://127.0.0.1:{helpers.serve(self, web.handler('public')).server_port}"

    def get(self, path):
        with mock.patch.object(settings, "now", return_value=NOW):
            return helpers.get(self.url + path)

    def test_no_runs(self):
        status, body = self.get("/")
        self.assertEqual(status, 200)
        self.assertIn("Nothing has been tested yet.", body.decode())

    def test_page_and_state(self):
        ledger.save(record())
        status, body = self.get("/")
        self.assertEqual(status, 200)
        self.assertIn("Recoverable. Photos not opened.", body.decode())
        self.assertIn("/api/state", body.decode())
        status, body = self.get("/api/state")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["verdict"], "recoverable")

    def test_wipe_checks_and_rehearsals_are_never_the_headline(self):
        ledger.save(record())
        ledger.save(record(run_id="2027-01-01T060000Z", kind="wipe_check", verdict=None, reason="ok"))
        ledger.save(record(run_id="2027-01-01T070000Z", kind="rehearsal", verdict="broken", reason="restore_failed"))
        self.assertEqual(json.loads(self.get("/api/state")[1])["verdict"], "recoverable")

    def test_only_a_wipe_check(self):
        ledger.save(record(kind="wipe_check", verdict=None, reason="ok"))
        self.assertIn("Nothing has been tested yet.", self.get("/")[1].decode())

    def test_nothing_private_leaves(self):
        ledger.save(leaky())
        for path in ("/", "/api/state"):
            body = self.get(path)[1].decode()
            for secret in SECRETS:
                self.assertNotIn(secret, body, (path, secret))

    def test_the_loss_grows_per_request(self):
        ledger.save(record())
        first = json.loads(self.get("/api/state")[1])["loss_text"]
        with mock.patch.object(settings, "now", return_value=NOW + dt.timedelta(hours=2)):
            later = json.loads(helpers.get(self.url + "/api/state")[1])["loss_text"]
        self.assertTrue(first.endswith("at most 4 hours."), first)
        self.assertTrue(later.endswith("at most 6 hours."), later)

    def test_healthz(self):
        self.assertEqual(helpers.get(self.url + "/healthz"), (200, b"ok\n"))

    def test_other_paths(self):
        for path in ("/runs", "/index.html", "/healthz/x", "/api/state/x", "/api/drill", "/web/page.html"):
            self.assertEqual(helpers.get(self.url + path)[0], 404, path)

    def test_only_get(self):
        for method in ("POST", "PUT", "DELETE", "HEAD", "PATCH", "BREW"):
            for path in ("/", "/healthz", "/api/state", "/api/drill", "/nothing"):
                status, body = helpers.request(method, self.url + path)
                self.assertEqual(status, 405, (method, path))
                self.assertEqual(body, b"" if method == "HEAD" else b"Only GET is allowed here.\n")

    def test_silent_client(self):
        with mock.patch.object(settings, "REQUEST_TIMEOUT_S", 0.5):
            port = helpers.serve(self, web.handler("public")).server_port
        self.assertTrue(helpers.closed_on_silence(port))

    def test_page_has_no_buttons(self):
        body = self.get("/")[1].decode().lower()
        for word in ("<form", "<button", "method=\"post\"", "token"):
            self.assertNotIn(word, body)

    def test_planted_label_without_javascript(self):
        ledger.save(record(planted="cut_off"))
        body = self.get("/")[1].decode()
        page = body.split("<script>")[0]                      # what is shown before any script runs
        self.assertRegex(page, r'<div class="badge" id="planted">Planted by us for the demo</div>')

    def test_no_planted_label_for_a_normal_run(self):
        ledger.save(record())
        page = self.get("/")[1].decode().split("<script>")[0]
        self.assertRegex(page, r'<div class="badge" id="planted" hidden>')

    def test_huge_numbers(self):
        ledger.save(record(recover_seconds=10 ** 400))
        status, body = self.get("/api/state")
        self.assertEqual(status, 200)
        self.assertIsNone(json.loads(body)["recover_seconds"])
        self.assertEqual(self.get("/")[0], 200)

    def test_headline_is_escaped(self):
        with mock.patch.object(web.verdict, "headline", return_value="<script>alert(1)</script>"):
            ledger.save(record())
            body = self.get("/")[1].decode()
        self.assertNotIn("<script>alert(1)", body)
        self.assertIn("&lt;script&gt;", body)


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
