import concurrent.futures
import datetime as dt
import html.parser
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from unittest import mock

from agent import ledger, web
from common import settings
from tests import helpers

NOW = dt.datetime(2027, 1, 1, 5, 0, 49, tzinfo=dt.timezone.utc)
FIELDS = {"headline", "verdict", "reason", "kind", "started_at", "finished_at", "planted", "recover_seconds",
          "last_proven_at", "loss_text", "checks", "findings", "explanation", "stages", "notes_expected",
          "notes_restored", "photos_expected", "photos_opened", "usual_checks", "investigation", "nights",
          "next_run_at", "overdue", "report_saved",
          "photos_found",                       # the contract's list, and nothing else; photos_found from slice 4
          "app_notes_expected", "app_notes_shown",                      # slice 8
          "accepted_at"}                                                # slice 10
SECRETS = ("owner-kim", "10.0.0.5", "sprite.internal", "conn_", "heliotrope-ledger", "memos.dump", "restored-5f0c9a1e",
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
                                    check("app_opens", "pass", detail="240 of 240 notes and comments",
                                          expected=240, actual=240),
                                    check("photo_files", "not_checked"),
                                    check("photos_open", "not_checked"), check("looks_like_last_proven", "not_checked")],
                         "timings": {"download_s": 0.5, "restore_db_s": 0.4, "unpack_files_s": 0.1, "checks_s": 0.6},
                         "facts": {"expected": {"notes": 240, "photos": 20}, "restored": {"notes": 240, "photos": 20}}}],
           "last_proven": {"backup_id": "2027-01-01T020003Z", "taken_at": "2027-01-01T02:00:03Z", "tried_tonight": True},
           "recover_seconds": 1.6}
    run.update(change)
    return run


def leaky():
    """A record with private things in every place they could hide."""
    run = record(error="Traceback at 10.0.0.5", account="owner-kim", checkpoint="v7", reason="ok", planted="no_wipe")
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
                         ["pass", "pass", "pass", "pass", "pass", "not_checked", "not_checked", "not_checked"])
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

    def test_impossible_times(self):
        view = web.public_view(record(finished_at="2027-13-45T99:00:00Z", started_at="2027-02-30T05:00:00Z",
                                      last_proven={"taken_at": "2027-01-01T25:00:00Z"}), NOW)
        self.assertEqual((view["finished_at"], view["started_at"], view["last_proven_at"]), (None, None, None))

    def test_not_recoverable(self):
        run = record(verdict="broken", reason="checksum_differs", attempts=[], recover_seconds=None)
        view = web.public_view(run, NOW)
        self.assertEqual(view["headline"], "Broken. The backup changed after it was made.")
        self.assertEqual(view["checks"], [])

    def test_no_last_proven(self):
        view = web.public_view(record(verdict="not_tested", reason="wipe_not_proven", last_proven=None), NOW)
        self.assertIsNone(view["last_proven_at"])
        self.assertEqual(view["loss_text"], "No backup has been proven yet.")

    def test_last_proven_unreadable_is_not_none(self):
        for odd in ({"unreadable": True}, "x", [], {"taken_at": "yesterday"}):
            with self.subTest(odd):
                view = web.public_view(record(verdict="not_tested", reason="last_proven_unreadable", last_proven=odd), NOW)
                self.assertIsNone(view["last_proven_at"])
                self.assertEqual(view["loss_text"], "The record of the last good backup could not be read.")

    def broken(self, **change):
        """Tonight's backup does not restore, and an older one does."""
        good = record()["attempts"][0]
        bad = {**good, "checks": [check("restores", "fail", detail="could not read from input file: end of file")],
               "facts": {"expected": {"notes": 240, "photos": 20}, "restored": {"notes": 0}},
               "usual_check": {"list_exit": 0}}
        older = {**good, "backup_id": "2026-12-31T020003Z", "usual_check": {"list_exit": 0}}
        return record(verdict="broken", reason="restore_failed", attempts=[bad, older],
                      walk_back={"result": "found", "backup_id": "2026-12-31T020003Z", "taken_at": "2026-12-31T02:00:03Z",
                                 "tried": 1},
                      last_proven={"backup_id": "2026-12-31T020003Z", "taken_at": "2026-12-31T02:00:03Z",
                                   "tried_tonight": True}, **change)

    def test_broken_and_an_older_one_works(self):
        view = web.public_view(self.broken(), NOW)
        self.assertLessEqual(set(view), FIELDS)
        self.assertEqual(view["headline"], "Broken. The newest backup does not restore. The newest one that works is from "
                                           "31 Dec, 02:00 UTC.")
        self.assertEqual(view["checks"], [{"label": "The database restores", "status": "fail"}])    # the newest one's
        self.assertEqual((view["notes_expected"], view["notes_restored"]), (240, 0))
        self.assertEqual(view["loss_text"], "If the app broke now, you'd lose at most 28 hours.")
        self.assertNotIn("2026-12-31T020003Z", json.dumps(view))

    def test_usual_checks(self):
        says = lambda run: [(c["label"], c["says"]) for c in web.public_view(run, NOW)["usual_checks"]]
        job, file = ("The backup job said", "finished"), ("File in Box", "yes")
        run = self.broken()
        self.assertEqual(says(run), [job, file, ("Quick look (pg_restore --list)", "fine")])
        run["attempts"][0]["usual_check"] = {"list_exit": 1}
        self.assertEqual(says(run), [job, file, ("Quick look (pg_restore --list)", "failed")])
        for odd in (None, "x", {}, {"list_exit": None}, {"list_exit": "0"}, {"list_exit": False}):
            run["attempts"][0]["usual_check"] = odd
            self.assertEqual(says(run), [], odd)                     # nothing is claimed about a look nobody took
        self.assertEqual(says(record()), [])                         # a run from before slice 3
        self.assertEqual(says(record(verdict="no_backup", reason="none_arrived", backup_id=None)), [])

    def test_findings(self):
        real = ["There are no notes.", "There is no active admin.",
                "Notes and comments: 240 in the last good backup, none now.",
                "Attachments: 20 in the last good backup, none now.", "Accounts: 1 in the last good backup, none now."]
        odd = ["<b>x</b>", "heliotrope-ledger", "Accounts: owner in the last good backup, none now.",
               "There are no notes. heliotrope-ledger", "x There are no notes.", "There are no notes.\n", 5, None, ["x"]]
        run = record(verdict="looks_wrong", reason="looks_wrong", findings=real + odd)
        self.assertEqual(web.public_view(run, NOW)["findings"], real)
        for none in (None, "There are no notes.", {}, 5):
            self.assertEqual(web.public_view(record(findings=none), NOW)["findings"], [])
        self.assertEqual(web.public_view(record(), NOW)["findings"], [])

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


class AppLine(unittest.TestCase):
    """Slice 8: "The app opens and shows 240 of 240 notes and comments." From the app_opens check's own two numbers,
    and only when it passed or failed."""

    def view(self, status, actual, expected=240):
        run = record()
        run["attempts"][0]["checks"][4] = check("app_opens", status, expected=expected, actual=actual)
        found = web.public_view(run, NOW)
        return found["app_notes_expected"], found["app_notes_shown"]

    def test_counted(self):
        self.assertEqual(self.view("pass", 240), (240, 240))
        self.assertEqual(self.view("fail", 238), (240, 238))
        self.assertEqual(self.view("fail", 0), (240, 0))

    def test_not_claimed(self):
        self.assertEqual(self.view("error", 240), (None, None))
        self.assertEqual(self.view("not_checked", None, None), (None, None))
        self.assertEqual(self.view("pass", None, None), (None, None))        # no active admin: not listed
        for odd in ("240", True, -1, 2.5, None, [240], float("nan")):
            self.assertEqual(self.view("pass", odd), (None, None), odd)
            self.assertEqual(self.view("fail", 238, expected=odd), (None, None), odd)
        for status in ("odd", None):
            self.assertEqual(self.view(status, 240), (None, None), status)
        view = web.public_view(record(attempts=[]), NOW)
        self.assertEqual((view["app_notes_expected"], view["app_notes_shown"]), (None, None))

    def test_the_words_on_the_page(self):
        with open(web.PAGE) as f:
            page = f.read()
        for words in ("The app opens and shows", "The app shows", "app_notes_expected", "app_notes_shown"):
            self.assertIn(words, page)


class PhotoLine(unittest.TestCase):
    """Slice 4: "20 of 20 photo files are in the backup and undamaged. Not opened in the app." From the check's count
    only, and only when the check ran."""

    def view(self, status, actual, expected=20):
        run = record()
        run["attempts"][0]["checks"][5] = check("photo_files", status, expected=expected, actual=actual)
        return web.public_view(run, NOW)

    def test_counted(self):
        self.assertEqual((self.view("pass", 20)["photos_found"], self.view("pass", 20)["photos_expected"]), (20, 20))
        self.assertEqual(self.view("fail", 18)["photos_found"], 18)

    def test_not_claimed(self):
        self.assertIsNone(self.view("not_checked", None)["photos_found"])      # a backup from before the check
        self.assertIsNone(self.view("error", 20)["photos_found"])
        for odd in ("20", True, -1, 2.5, None, [20]):
            self.assertIsNone(self.view("pass", odd)["photos_found"], odd)
        self.assertIsNone(web.public_view(record(attempts=[]), NOW)["photos_found"])

    def test_the_count_is_the_checks_own(self):
        # the facts count every photo, also those Memos keeps inside the database, which have no file to check
        self.assertEqual((self.view("pass", 19, expected=19)["photos_found"],
                          self.view("pass", 19, expected=19)["photos_expected"]), (19, 19))
        self.assertEqual(self.view("not_checked", None, expected=None)["photos_expected"], 20)

    def test_the_words_on_the_page(self):
        with open(web.PAGE) as f:
            page = f.read()
        self.assertIn("photo files are in the backup and undamaged. Not opened in the app.", page)
        self.assertIn("photos_found", page)

    def test_the_line_under_the_columns(self):
        # Slice 6: on looks_wrong it is the backup Restore uses; after a walk back that is a newly proven one
        with open(web.PAGE) as f:
            script = f.read().split("<script>")[1]
        self.assertRegex(script, r's\.verdict === "looks_wrong"\s*\?\s*"Restore uses the backup from"\s*:\s*'
                                 r'"The last good backup is from"')
        self.assertEqual(script.count("The last good backup is from"), 1)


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
        ledger.save(record(run_id="2027-01-01T080000Z", kind="gate", verdict="broken", reason="restore_failed"))
        self.assertEqual(json.loads(self.get("/api/state")[1])["verdict"], "recoverable")

    def test_each_kind_that_may_be_the_headline(self):
        for n, kind in enumerate(("nightly", "second_chance", "manual")):
            ledger.save(record(run_id=f"2027-01-01T0{n + 6}0000Z", kind=kind, verdict="broken", reason="restore_failed"))
            self.assertEqual(json.loads(self.get("/api/state")[1])["kind"], kind)

    def test_the_schedule(self):
        settings.write_json(settings.config_path(), {"timezone": "UTC", "backup_at": "02:00", "drill_at": "05:00"})
        ledger.save(record(kind="nightly", started_at="2027-01-01T05:00:02Z", verdict="not_tested",
                           reason="box_unavailable"))
        state = json.loads(self.get("/api/state")[1])          # NOW is 05:00:49: tonight has no verdict yet
        self.assertLessEqual(set(state), FIELDS)
        self.assertEqual(state["nights"], [{"time": "2027-01-01T05:00:02Z", "verdict": "not_tested", "kind": "nightly"}])
        self.assertEqual((state["next_run_at"], state["overdue"]), ("2027-01-01T06:07:00Z", False))
        page = self.get("/")[1].decode().split("<script>")[0]
        self.assertRegex(page, r'<p class="warn" id="overdue" hidden>')
        with mock.patch.object(settings, "now", return_value=NOW + dt.timedelta(hours=26)):
            state = json.loads(helpers.get(self.url + "/api/state")[1])
            page = helpers.get(self.url + "/")[1].decode().split("<script>")[0]
        self.assertEqual((state["next_run_at"], state["overdue"]), ("2027-01-03T05:00:00Z", True))   # 07:00 the next day
        self.assertRegex(page, r'<p class="warn" id="overdue">The drill is overdue: no scheduled drill has run '
                               r'for more than a day.</p>')

    def test_with_nothing_yet(self):
        state = json.loads(self.get("/api/state")[1])
        self.assertEqual((state["headline"], state["nights"], state["overdue"], state["next_run_at"]),
                         ("Nothing has been tested yet.", [], False, "2027-01-01T06:07:00Z"))   # the 06:07 run will go

    def test_an_odd_config_does_not_take_the_page_down(self):
        ledger.save(record(kind="nightly"))
        for config in ({"timezone": "Mars/Olympus"}, {"drill_at": "five"}, {"backup_at": "2"}, {"timezone": 5}):
            with self.subTest(config):
                settings.write_json(settings.config_path(), config)
                status, body = self.get("/api/state")
                self.assertEqual(status, 200)
                state = json.loads(body)
                self.assertEqual(state["verdict"], "recoverable")
                self.assertLessEqual(set(state), FIELDS)
                self.assertEqual(self.get("/")[0], 200)

    def test_report_not_saved_yet(self):
        ledger.save(record(report_saved=False))
        self.assertIs(json.loads(self.get("/api/state")[1])["report_saved"], False)
        page = self.get("/")[1].decode().split("<script>")[0]
        self.assertRegex(page, r'<p class="small" id="report">Report not saved yet.</p>')
        ledger.save(record(report_saved=True))
        self.assertIs(json.loads(self.get("/api/state")[1])["report_saved"], True)
        self.assertRegex(self.get("/")[1].decode().split("<script>")[0], r'<p class="small" id="report" hidden>')
        for odd in (None, "no", 0):                              # an old record, or an odd one: nothing is claimed
            ledger.save(record(report_saved=odd))
            self.assertIsNone(json.loads(self.get("/api/state")[1])["report_saved"])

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


class RestoreStandIn:
    """The restore service on demo-app, in this process: it records what it is sent and answers as told."""

    def __init__(self, test):
        self.posted, self.asked = [], []
        self.start = (202, None)          # None: the job ID it was sent
        self.progress = {"state": "running", "step": "download", "steps": [{"name": "download", "seconds": 1.2}],
                         "error": None, "live_untouched": True}
        self.progress_status, self.health, self.slow_s = 200, [], 0        # health: statuses of the first /health
        self.cut = False                  # True: answers to POST /restore and GET /restore/.. are cut short
        stand_in = self

        class Handler(helpers.Quiet):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                stand_in.posted.append((self.path, body))
                time.sleep(stand_in.slow_s)
                answer = stand_in.start[1] if stand_in.start[1] is not None else {"job_id": body.get("job_id")}
                self.send(stand_in.start[0], json.dumps(answer).encode(), stand_in.cut)

            def do_GET(self):
                stand_in.asked.append(self.path)
                if self.path == "/health":
                    return self.send(stand_in.health.pop(0) if stand_in.health else 200, b'{"ok": true}')
                self.send(stand_in.progress_status, json.dumps(stand_in.progress).encode(), stand_in.cut)
        self.url = f"http://127.0.0.1:{helpers.serve(test, Handler).server_port}"
        helpers.use(test, {"RD_RESTORE_URL": self.url})


GOOD_RECORD = {"format": 1, "backup_id": "2026-12-31T020003Z", "taken_at": "2026-12-31T02:00:03Z",
               "proven_at": "2026-12-31T05:00:41Z", "run_id": "2026-12-31T050002Z", "dump_sha256": "a" * 64,
               "files_sha256": "b" * 64, "tables": {"memo": {"rows": 13, "columns": {}}, "user": {"rows": 1, "columns": {}}},
               "facts": {"notes": 12, "photos": 3, "empty_notes": 0, "active_admins": 1}, "photos": "pass"}


class Owner(unittest.TestCase):
    """Slice 4: the owner page, behind Fly's sign-in. It has the buttons; every POST needs its token, the
    same-origin header and the typed name, and Restore always uses the record in Box, read when it is pressed."""

    def setUp(self):
        helpers.use(self, {"RD_BASE": helpers.workdir(self), "RD_BOX_PATIENCE_S": "0.3", "RD_BOX_FIRST_WAIT_S": "0.01",
                           "RD_BOX_LONGEST_WAIT_S": "0.05", "RD_WAKE_PATIENCE_S": "0.5", "RD_POLL_S": "0.05"})
        self.box = helpers.SmallBox(self)
        self.restore = RestoreStandIn(self)
        self.url = f"http://127.0.0.1:{helpers.serve(self, web.handler('owner')).server_port}"
        patcher = mock.patch("subprocess.Popen")
        self.popen = patcher.start()
        self.addCleanup(patcher.stop)

    def record(self, name="2026-12-31T050002Z.json", record=GOOD_RECORD):
        root = self.box.folder_named("restore-drill") or self.box.add_folder("restore-drill", "0")
        folder = self.box.folder_named("restore-drill", "last-good") or self.box.add_folder("last-good", root)
        self.box.add_file(name, folder, record if isinstance(record, bytes) else json.dumps(record).encode())

    def token(self):
        status, body = helpers.get(self.url + "/")
        self.assertEqual(status, 200)
        found = re.search(r'<meta name="token" content="([^"]+)">', body.decode())
        self.assertIsNotNone(found, "the owner page carries its token")
        return found[1]

    def post(self, path, body=None, token=None, site="same-origin", raw=None):
        headers = {"Content-Type": "application/json", "X-Token": self.token() if token is None else token}
        if site is not None:
            headers["Sec-Fetch-Site"] = site
        data = raw if raw is not None else json.dumps({"type_name": "memos"} if body is None else body).encode()
        status, answer = helpers.request("POST", self.url + path, headers, data=data)
        try:
            return status, json.loads(answer)
        except ValueError:
            return status, answer

    def test_the_page_has_the_buttons_and_a_token(self):
        body = helpers.get(self.url + "/")[1].decode()
        self.assertIn("<button", body)
        self.assertGreaterEqual(len(self.token()), 20)
        self.assertEqual(self.token(), self.token())              # the same for this service's life
        public = f"http://127.0.0.1:{helpers.serve(self, web.handler('public')).server_port}"
        text = helpers.get(public + "/")[1].decode().lower()
        self.assertNotIn(self.token().lower(), text)
        self.assertNotIn("<button", text)

    def test_it_shows_the_same_state(self):
        ledger.save(record())
        self.assertEqual(json.loads(helpers.get(self.url + "/api/state")[1])["verdict"], "recoverable")
        self.assertEqual(helpers.get(self.url + "/healthz")[0], 200)

    def settled(self, url=None):
        """What GET /api/restore shows once the press is no longer being asked for."""
        for _ in range(200):
            shown = self.progress(url)
            if shown.get("state") != "asking":
                return shown
            time.sleep(0.05)
        self.fail("still asking")

    def finish(self):
        """The restore service says the last restore is done, and the page has seen it."""
        self.restore.progress = {**self.restore.progress, "state": "done"}
        self.assertEqual(self.settled()["state"], "done")

    def test_restore(self):
        self.record()
        status, answer = self.post("/api/restore")
        self.assertEqual(status, 202, answer)
        self.assertEqual(self.settled()["state"], "running")
        [(path, sent)] = self.restore.posted
        sent = dict(sent)
        self.assertRegex(sent.pop("job_id"), r"^[0-9a-f]{16}$")      # made by the agent, at random
        self.assertEqual((path, sent), ("/restore", {
            "backup_id": GOOD_RECORD["backup_id"], "dump_sha256": "a" * 64, "files_sha256": "b" * 64,
            "recipe": helpers.DEFAULT_RECIPE, "expected": {"tables": GOOD_RECORD["tables"]}}))   # no recipe: the default
        self.finish()
        self.assertEqual(self.post("/api/restore")[0], 202)
        self.settled()
        self.assertNotEqual(self.restore.posted[1][1]["job_id"], self.restore.posted[0][1]["job_id"])

    def test_read_from_box_when_pressed(self):
        self.record()
        self.assertEqual(self.post("/api/restore")[0], 202)
        self.finish()
        person = {**helpers.DEFAULT_RECIPE, "origin": "person"}
        newer = {**GOOD_RECORD, "backup_id": "2027-01-01T020003Z", "taken_at": "2027-01-01T02:00:03Z",
                 "dump_sha256": "c" * 64, "recipe": person}
        self.record("2027-01-01T050002Z.json", newer)
        self.assertEqual(self.post("/api/restore")[0], 202)
        self.settled()
        sent = self.restore.posted[-1][1]
        self.assertEqual((sent["backup_id"], sent["dump_sha256"], sent["recipe"]), (newer["backup_id"], "c" * 64, person))

    def assert_nothing_done(self):
        self.assertEqual(self.restore.posted, [])
        self.popen.assert_not_called()

    def test_every_post_needs_the_token(self):
        self.record()
        for path in ("/api/restore", "/api/drill"):
            for token in ("", "x" * 43, self.token() + "x", self.token().upper()):
                with self.subTest(path=path, token=token):
                    self.assertEqual(self.post(path, token=token)[0], 403)
        self.assert_nothing_done()

    def test_every_post_needs_the_same_origin(self):
        self.record()
        for path in ("/api/restore", "/api/drill"):
            for site in (None, "cross-site", "same-site", "none", "Same-Origin "):
                with self.subTest(path=path, site=site):
                    self.assertEqual(self.post(path, site=site)[0], 403)
        self.assert_nothing_done()

    def test_the_typed_name(self):
        self.record()
        for body in ({"type_name": "Memos"}, {"type_name": " memos"}, {"type_name": "memo"}, {}, [], {"type_name": None}):
            with self.subTest(body):
                self.assertEqual(self.post("/api/restore", body)[0], 400)
        for raw in (b"", b"not json", b'"memos"'):
            self.assertEqual(self.post("/api/restore", raw=raw)[0], 400, raw)
        self.assert_nothing_done()

    def refused(self, sent=False):
        """The press is answered at once; the refusal then shows in GET /api/restore."""
        status, answer = self.post("/api/restore")
        self.assertEqual(status, 202, answer)
        shown = self.settled()
        self.assertEqual((shown["state"], shown["live_untouched"]), ("error", True), shown)
        self.assertIsInstance(shown.get("error"), str)
        self.assertTrue(shown["error"])
        if not sent:
            self.assertEqual(self.restore.posted, [])
        return shown["error"]

    def test_no_record_unreadable_or_box_down(self):
        words = [self.refused()]                                   # no record at all
        self.record(record=b"{")
        words.append(self.refused())
        self.box.outage = lambda: 500
        words.append(self.refused())
        self.assertEqual(len(set(words)), 3, words)               # each says why
        for w in words:
            self.assertNotIn("/", w)

    def test_a_restore_already_running(self):
        self.record()
        self.restore.start = (409, {})
        self.assertEqual(self.refused(sent=True), "A restore or a backup is already running on the notes app.")

    def test_the_restore_service_does_not_answer(self):
        self.record()
        helpers.use(self, {"RD_RESTORE_URL": f"http://127.0.0.1:{helpers.free_port()}"})
        self.assertIn("Nothing was sent", self.refused())

    def progress(self, url=None):
        status, body = helpers.get((url or self.url) + "/api/restore")
        self.assertEqual(status, 200)
        return json.loads(body)

    def test_progress(self):
        self.assertEqual(self.progress(), {})                       # nothing asked yet
        self.record()
        self.post("/api/restore")
        self.restore.progress = {**self.restore.progress, "data_dir": "/home/sprite/memos-data", "db": "memos_restore_x"}
        shown = self.settled()
        self.assertEqual(shown, {"state": "running", "step": "download", "steps": [{"name": "download", "seconds": 1.2}],
                                 "error": None, "live_untouched": True})
        self.assertEqual(self.restore.asked[-1], "/restore/" + self.restore.posted[-1][1]["job_id"])
        self.restore.progress = {"state": "<b>", "steps": "x", "live_untouched": "yes"}
        odd = self.progress()
        self.assertNotIn("<b>", json.dumps(odd))
        self.assertIsNot(odd.get("live_untouched"), True)          # never claimed without an answer that says so
        self.restore.progress = {**shown, "state": "error", "error": "Traceback: /home/sprite/memos-data heliotrope-ledger"}
        error = self.progress()["error"]
        self.assertTrue(error)
        for private in ("Traceback", "/home", "heliotrope"):
            self.assertNotIn(private, error)
        fixed = "The backup in Box is not the one that was proven."      # a new restore: the last one has ended
        self.restore.progress = {**shown, "state": "error", "error": fixed}
        self.post("/api/restore")
        self.assertEqual(self.settled()["error"], fixed)

    def test_it_wakes_the_notes_app_first(self):
        self.record()
        self.restore.health = [503, 503]                          # waking up
        self.assertEqual(self.post("/api/restore")[0], 202)
        self.settled()
        self.assertEqual(self.restore.asked[:4], ["/health"] * 3 + ["/restore/" + self.restore.posted[0][1]["job_id"]])
        self.assertEqual(len(self.restore.posted), 1)             # asked until it answered, then the restore

    def test_it_does_not_wake(self):
        self.record()
        self.restore.health = [503] * 1000
        self.assertIn("Nothing was sent", self.refused())

    def test_a_slow_answer_may_have_started_it(self):
        self.record()
        helpers.use(self, {"RD_HTTP_TIMEOUT_S": "0.3"})
        self.restore.slow_s = 1
        self.assertEqual(self.post("/api/restore")[0], 202)
        self.assertEqual(self.settled()["state"], "running")          # and the page goes on asking
        self.assertEqual(self.restore.asked[-1], "/restore/" + self.restore.posted[0][1]["job_id"])

    def test_a_server_error_or_a_cut_answer_may_have_started_it(self):
        self.record()
        for start, cut in (((500, {}), False), ((502, {}), False), ((202, None), True)):
            with self.subTest(start=start, cut=cut):
                self.restore.start, self.restore.cut = start, cut
                self.restore.progress = {**self.restore.progress, "state": "running"}
                self.assertEqual(self.post("/api/restore")[0], 202)
                self.restore.cut = False
                self.assertEqual(self.settled()["state"], "running")
                self.assertEqual(self.restore.asked[-1], "/restore/" + self.restore.posted[-1][1]["job_id"])
                self.finish()

    def test_a_cut_progress_answer_is_no_answer(self):
        self.record()
        self.post("/api/restore")
        self.settled()
        self.restore.cut = True
        self.assertEqual(self.progress()["state"], None)              # the page keeps asking
        self.restore.cut = False
        self.assertEqual(self.progress()["state"], "running")

    def test_a_job_the_service_no_longer_knows(self):
        self.record()
        self.post("/api/restore")
        self.settled()
        self.restore.progress_status = 404                           # the service was restarted
        self.assertEqual(self.progress(), {
            "state": "unknown", "step": None, "steps": [], "live_untouched": False,
            "error": "The restore service was restarted, so the result is not known. Open the notes app to see. "
                     "If a swap was half done, it was undone."})

    def blocked(self):
        """Holds every read of last-good until the returned event is set."""
        release, real = threading.Event(), ledger.last_good

        def last_good():
            release.wait(30)
            return real()
        patcher = mock.patch.object(ledger, "last_good", last_good)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(release.set)
        return release

    def test_the_press_is_answered_at_once(self):
        # Fly cuts a request at 100 s, and reading Box may take 15 minutes: the press only starts the asking
        self.record()
        release = self.blocked()
        self.assertEqual(self.post("/api/restore"), (202, {}))
        self.assertEqual(self.progress(), {"state": "asking", "step": None, "steps": [], "error": None,
                                           "live_untouched": True})
        self.assertEqual(self.restore.posted, [])
        release.set()
        self.assertEqual(self.settled()["state"], "running")
        self.assertEqual(len(self.restore.posted), 1)

    def test_one_at_a_time(self):
        self.record()
        release = self.blocked()
        self.post("/api/restore")
        for _ in range(2):                                           # while asking, then while running
            status, answer = self.post("/api/restore")
            self.assertEqual(status, 409)
            self.assertTrue(answer["error"])
            release.set()
            self.settled()
        self.assertEqual(len(self.restore.posted), 1)
        self.finish()
        self.assertEqual(self.post("/api/restore")[0], 202)

    def test_too_late_to_send(self):
        self.record()
        self.restore.health = [503] * 8                              # 0.4 s of waking
        with mock.patch.object(web, "SEND_BY_S", 0.2):
            self.assertEqual(self.refused(), "This took too long, so nothing was sent. Press Restore again.")

    def restarted(self):
        """The owner service started again, with the same folder."""
        return f"http://127.0.0.1:{helpers.serve(self, web.handler('owner')).server_port}"

    def test_a_result_is_kept(self):
        self.record()
        self.post("/api/restore")
        self.finish()
        asked = len(self.restore.asked)
        self.restore.progress_status = 404                           # the restore service was restarted since
        self.assertEqual(self.progress()["state"], "done")           # never asked again
        self.assertEqual(self.progress(self.restarted())["state"], "done")     # also after a restart of the page
        self.assertEqual(len(self.restore.asked), asked)

    def test_a_running_restore_survives_a_restart_of_the_page(self):
        self.record()
        self.post("/api/restore")
        self.settled()
        url = self.restarted()
        self.assertEqual(self.progress(url)["state"], "running")
        self.assertEqual(self.restore.asked[-1], "/restore/" + self.restore.posted[0][1]["job_id"])
        self.assertEqual(self.post("/api/restore")[0], 409)          # still one at a time

    def test_the_page_restarted_while_asking(self):
        self.record()
        release = self.blocked()
        self.post("/api/restore")
        shown = self.progress(self.restarted())
        self.assertEqual(shown, {"state": "unknown", "step": None, "steps": [], "live_untouched": False,
                                 "error": "The page was restarted before the restore was sent, or just after. "
                                          "Open the notes app to see."})
        release.set()
        self.settled()                                                # the old one ends before the test does

    def test_an_unreadable_record_of_the_last_restore(self):
        for data in (b"{", b"[]", b'{"id": "x"}', b'{"id": 5, "shown": {"state": "done"}}'):
            with self.subTest(data):
                with open(os.path.join(settings.BASE, "restore.json"), "wb") as f:
                    f.write(data)
                self.assertEqual(self.progress(self.restarted()), {})

    def test_the_service_stops_answering(self):
        self.record()
        self.post("/api/restore")
        self.settled()
        helpers.use(self, {"RD_RESTORE_URL": f"http://127.0.0.1:{helpers.free_port()}"})
        shown = self.progress()
        self.assertIn("state", shown)                               # {} would mean nothing was asked
        self.assertIsNone(shown["state"])
        with open(web.PAGE) as f:
            page = f.read()
        self.assertIn("The restore service on the notes app does not answer.", page)   # and it goes on asking

    def test_drill(self):
        status, _ = self.post("/api/drill", {})
        self.assertEqual(status, 202)
        self.popen.assert_called_once()
        argv = self.popen.call_args.args[0]
        self.assertEqual(argv[-4:], ["-m", "agent.night", "--kind", "manual"])
        self.assertTrue(self.popen.call_args.kwargs.get("start_new_session"))     # detached: it outlives the request

    def test_the_public_page_refuses_them(self):
        public = f"http://127.0.0.1:{helpers.serve(self, web.handler('public')).server_port}"
        self.record()
        for path in ("/api/restore", "/api/drill"):
            status, _ = helpers.request("POST", public + path, {"Sec-Fetch-Site": "same-origin"},
                                        data=b'{"type_name": "memos"}')
            self.assertEqual(status, 405)
        self.assertEqual(helpers.get(public + "/api/restore")[0], 404)
        self.assert_nothing_done()


APPROVED = {"at": "2027-01-01T18:00:00Z", "reason": "heliotrope-ledger is why"}      # the reason is the owner's own
ACCEPTED = "Accepted by the owner on 1 Jan 2027, 18:00 UTC."
TYPE_A_REASON = "Type a reason, up to 300 characters."
NEWER = "There is a newer result. Reload the page."
PLANTED_WORDS = "We broke this backup on purpose, so it can't be accepted."


class Accepted(unittest.TestCase):
    """Slice 10: an accepted run shows when, never why; only the owner page has the run's ID."""

    def test_there_missing_and_odd(self):
        self.assertEqual(web.public_view(looks_wrong(approved=APPROVED), NOW)["accepted_at"], "2027-01-01T18:00:00Z")
        self.assertIsNone(web.public_view(looks_wrong(), NOW)["accepted_at"])
        for odd in (None, "x", [], {}, {"at": None}, {"at": "2027-01-01"}, {"at": "2027-13-01T18:00:00Z"}, {"at": 5},
                    {"at": "<b>2027-01-01T18:00:00Z</b>"}):
            with self.subTest(odd):
                self.assertIsNone(web.public_view(looks_wrong(approved=odd), NOW)["accepted_at"])

    def test_the_reason_never_leaves(self):
        run = looks_wrong(approved=APPROVED)
        for text in (json.dumps(web.public_view(run, NOW)), ledger.markdown(run)):
            self.assertNotIn("heliotrope", text)

    def test_in_the_report(self):
        report = ledger.markdown(looks_wrong(approved=APPROVED))
        self.assertIn(f"\n{ACCEPTED}\n", report)
        self.assertNotIn("Accepted", ledger.markdown(looks_wrong()))

    def test_the_state_and_the_page(self):
        base = _folder(self, looks_wrong(approved=APPROVED))
        public, owner = _server(self, base), _server(self, base, "owner")
        shown, owners = (json.loads(helpers.get(url + "/api/state")[1]) for url in (public, owner))
        self.assertNotIn("run_id", shown)
        self.assertEqual(owners, {**shown, "run_id": "2027-01-01T050002Z"})
        self.assertLessEqual(set(shown), FIELDS)
        for url in (public, owner):
            page = helpers.get(url + "/")[1].decode()                          # also without JavaScript
            self.assertIn(f'<p id="accepted">{ACCEPTED}</p>', page)
            self.assertNotIn("heliotrope", page)
        self.assertIn('<p id="accepted"></p>', helpers.get(_server(self, _folder(self, looks_wrong())) + "/")[1].decode())
        self.assertIsNone(json.loads(helpers.get(_server(self, mode="owner") + "/api/state")[1])["run_id"])


class Expected(unittest.TestCase):
    """Slice 10: POST /api/expected, only on the owner page, checked as the other posts; approve runs in the
    background, and GET /api/expected says how it went."""

    BODY = {"run_id": "2027-01-01T050002Z", "reason": "I imported my old notes."}
    token, post, restarted = Owner.token, Owner.post, Owner.restarted

    def setUp(self):
        Owner.setUp(self)
        self.calls, self.release, self.outcome = [], threading.Event(), None
        self.release.set()

        def approve(run_id, reason):
            self.calls.append((run_id, reason))
            self.release.wait(30)
            if self.outcome:
                raise self.outcome
        patcher = mock.patch.object(ledger, "approve", approve)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.release.set)

    def expected(self, url=None):
        status, body = helpers.get((url or self.url) + "/api/expected")
        self.assertEqual(status, 200)
        return json.loads(body)

    def settled(self):
        for _ in range(200):
            shown = self.expected()
            if shown.get("state") != "asking":
                return shown
            time.sleep(0.05)
        self.fail("still asking")

    def test_nothing_asked_yet(self):
        self.assertEqual(self.expected(), {})

    def test_done(self):
        self.assertEqual(self.post("/api/expected", self.BODY), (202, {}))
        self.assertEqual(self.settled(), {"state": "done", "error": None, "run_id": self.BODY["run_id"]})
        self.assertEqual(self.calls, [(self.BODY["run_id"], self.BODY["reason"])])
        self.assertEqual(self.expected(self.restarted()), {})           # kept in memory only

    def test_answered_at_once_and_one_at_a_time(self):
        self.release.clear()
        self.assertEqual(self.post("/api/expected", self.BODY), (202, {}))
        self.assertEqual(self.expected(), {"state": "asking", "error": None, "run_id": self.BODY["run_id"]})
        status, answer = self.post("/api/expected", self.BODY)
        self.assertEqual(status, 409)
        self.assertTrue(answer["error"])
        self.release.set()
        self.assertEqual(self.settled()["state"], "done")
        self.assertEqual(self.post("/api/expected", self.BODY)[0], 202)
        self.settled()
        self.assertEqual(len(self.calls), 2)

    def test_the_answer_names_the_run_asked_about(self):
        # settled after the review, point 2: the page shows an answer only under the result it was asked about
        self.release.clear()
        self.post("/api/expected", self.BODY)
        self.assertEqual(self.expected()["run_id"], self.BODY["run_id"])
        self.release.set()
        self.assertEqual(self.settled()["run_id"], self.BODY["run_id"])
        self.post("/api/expected", {**self.BODY, "run_id": "2027-01-02T050002Z"})
        self.assertEqual(self.settled()["run_id"], "2027-01-02T050002Z")

    def test_refused(self):
        self.outcome = ledger.Refused(PLANTED_WORDS)
        self.post("/api/expected", self.BODY)
        self.assertEqual(self.settled(), {"state": "error", "error": PLANTED_WORDS, "run_id": self.BODY["run_id"]})

    def test_an_unforeseen_exception(self):
        self.outcome = RuntimeError("Traceback at /home/sprite heliotrope-ledger")
        with mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            self.post("/api/expected", self.BODY)
            shown = self.settled()
        self.assertEqual(shown, {"state": "error", "error": "That did not work.", "run_id": self.BODY["run_id"]})
        self.assertIn("heliotrope-ledger", err.getvalue())                # the details only on stderr

    def test_token_and_origin(self):
        for token in ("", self.token() + "x"):
            self.assertEqual(self.post("/api/expected", self.BODY, token=token)[0], 403)
        for site in (None, "cross-site", "same-site"):
            self.assertEqual(self.post("/api/expected", self.BODY, site=site)[0], 403)
        self.assertEqual((self.calls, self.expected()), ([], {}))

    def test_bad_bodies(self):
        run_id = self.BODY["run_id"]
        for raw in (b"", b"not json", b"[]", b'"x"', b"{}"):
            with self.subTest(raw):
                self.assertEqual(self.post("/api/expected", raw=raw), (400, {"error": TYPE_A_REASON}))
        for reason in ("", "   ", "x" * 301, "a\nb", None, 5):
            with self.subTest(reason):
                self.assertEqual(self.post("/api/expected", {"run_id": run_id, "reason": reason}),
                                 (400, {"error": TYPE_A_REASON}))
        for odd in ({"reason": "x"}, {"run_id": None, "reason": "x"}, {"run_id": 5, "reason": "x"}):
            with self.subTest(odd):
                self.assertEqual(self.post("/api/expected", odd), (400, {"error": NEWER}))
        self.assertEqual((self.calls, self.expected()), ([], {}))

    def test_the_public_page_refuses_both(self):
        public = f"http://127.0.0.1:{helpers.serve(self, web.handler('public')).server_port}"
        status, _ = helpers.request("POST", public + "/api/expected", {"Sec-Fetch-Site": "same-origin"},
                                    data=json.dumps(self.BODY).encode())
        self.assertEqual(status, 405)
        self.assertEqual(helpers.get(public + "/api/expected")[0], 404)
        self.assertEqual(self.calls, [])

    def test_only_the_owner_pages_post_calls_approve(self):
        # the model has no tools; nothing else in the code asks for an approval
        callers = []
        for folder in ("agent", "app", "bench", "common", "ops"):
            for name in os.listdir(os.path.join(helpers.ROOT, folder)):
                if name.endswith(".py"):
                    with open(os.path.join(helpers.ROOT, folder, name)) as f:
                        if re.search(r"\bapprove\(", f.read()):
                            callers.append(f"{folder}/{name}")
        self.assertEqual(sorted(callers), ["agent/ledger.py", "agent/web.py"])
        with open(os.path.join(helpers.ROOT, "agent", "web.py")) as f:
            self.assertEqual(len(re.findall(r"ledger\.approve\(", f.read())), 1)


class Command(unittest.TestCase):
    def run_web(self, *args):
        env = {k: v for k, v in os.environ.items() if not k.startswith("RD_")}
        env |= {"RD_BASE": helpers.workdir(self), "RD_LISTEN_HOST": "127.0.0.1"}
        proc = subprocess.Popen([sys.executable, "-m", "agent.web", *args], cwd=helpers.ROOT, env=env,
                                stderr=subprocess.DEVNULL)
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        return proc

    def page(self, mode):
        """(status, body) of the page in MODE, once it has started."""
        port = helpers.free_port()
        self.run_web(mode, str(port))
        for _ in range(100):
            try:
                return helpers.get(f"http://127.0.0.1:{port}/")
            except OSError:
                time.sleep(0.05)
        self.fail(f"the {mode} page did not start")

    def test_public(self):
        self.assertEqual(self.page("public")[0], 200)

    def test_owner(self):                  # slice 4: the owner page starts too
        self.assertIn("<button", self.page("owner")[1].decode())

    def test_unknown_mode(self):
        self.assertNotEqual(self.run_web("admin", str(helpers.free_port())).wait(5), 0)


ORG = "acme-test-org"          # a made-up organization: the real one is only in ops/local.env
FLY = r'''
import json, os, sys
here = os.environ["FAKE_FLY"]
args = sys.argv[1:]
if "--stdin" in args:
    sys.stdin.buffer.read()                      # what send() packs
with open(os.path.join(here, "log"), "a") as f:
    f.write(json.dumps(args) + "\n")
def told(name, default):
    try:
        with open(os.path.join(here, name)) as f:
            return f.read().strip()
    except FileNotFoundError:
        return default
said = " ".join(args)
if "common.settings get timezone" in said:
    if told("zone_fails", ""):
        sys.exit(1)
    print(told("zone", "UTC"))
elif "common.settings get clean_checkpoint" in said:
    print("v4")
elif "flock" in args:
    if told("change_on_lock", ""):
        with open(told("change_on_lock", ""), "a") as f:
            f.write("# changed while waiting\n")
    sys.exit(int(told("app_lock" if "/home/sprite/rd-app.lock" in args else "lock", "0")))
elif "timeout" in args:                          # the notes app answers after its restarts
    sys.exit(int(told("app_health", "0")))
elif args[:2] == ["sprites", "url"]:
    print(told("url", ""))
elif args[:3] == ["sprites", "automations", "get"]:
    sys.exit(int(told("schedules", "1")))
elif args[:3] == ["sprites", "checkpoint", "create"]:
    print('{"checkpoint": "v5"}')
'''


class Ops(unittest.TestCase):
    """ops/deploy.sh and ops/create.sh in a copy of ops/, with a stand-in fly and stand-in tests."""

    def setUp(self):
        self.root = helpers.workdir(self)
        self.fly = os.path.join(self.root, "fly-calls")
        bin_ = os.path.join(self.root, "home", ".fly", "bin")       # lib.sh puts this first in PATH
        for folder in (self.fly, bin_, os.path.join(self.root, "ops"), os.path.join(self.root, "tests")):
            os.makedirs(folder)
        for name in ("lib.sh", "deploy.sh", "create.sh"):
            with open(os.path.join(helpers.ROOT, "ops", name)) as f, open(os.path.join(self.root, "ops", name), "w") as g:
                g.write(f.read())
        for folder in ("common", "agent", "web", "app", "bench"):
            os.makedirs(os.path.join(self.root, folder))
            with open(os.path.join(self.root, folder, "x.py"), "w") as f:
                f.write("")
        self.env_file(MODEL_USD_IN="3", MODEL_USD_OUT="15")
        with open(os.path.join(self.root, "fly.py"), "w") as f:
            f.write(FLY)
        helpers.fake(bin_, "fly", f'exec {sys.executable} {self.root}/fly.py "$@"')
        helpers.fake(os.path.join(self.root, "tests"), "run.sh",
                     f'echo \'["tests"]\' >> {self.fly}/log; '
                     f'[ -f {self.fly}/change_in_tests ] && echo "# changed" >> "$(cat {self.fly}/change_in_tests)"; '
                     f'exit "$(cat {self.fly}/tests 2>/dev/null || echo 0)"')
        self.page(b"<html>Recoverable.</html>")
        self.signed_out(401, 401)

    def env_file(self, **values):
        values = {"ORG": ORG, "TZ_NAME": "UTC", "MODEL": "test-model-x", **values}
        with open(os.path.join(self.root, "ops", "local.env"), "w") as f:
            f.write("".join(f"{k}={v}\n" for k, v in values.items()))

    def tell(self, name, value):
        with open(os.path.join(self.fly, name), "w") as f:
            f.write(value)

    def page(self, body, status=200, picture=(200, "image/png")):
        """The public page: BODY with STATUS for every GET, but /preview.png answers PICTURE, (status, type)."""
        class Handler(helpers.Quiet):
            def do_GET(self):
                if self.path == "/preview.png":
                    self.send_response(picture[0])
                    self.send_header("Content-Type", picture[1])
                    self.send_header("Content-Length", "4")
                    self.end_headers()
                    self.wfile.write(b"\x89PNG")
                else:
                    self.send(status, body)
                self.close_connection = True
        self.tell("url", f"Your sprite: http://127.0.0.1:{helpers.serve(self, Handler).server_port}\n")

    def signed_out(self, owner, restore):
        """What the owner page and the restore service answer a signed-out visitor (slice 4). DEPLOY_OWNER_URL and
        DEPLOY_RESTORE_URL stand in for their addresses, for tests only."""
        self.addresses = {"DEPLOY_OWNER_URL": helpers.Fixed(self, owner, b"signed out").url + "/",
                          "DEPLOY_RESTORE_URL": helpers.Fixed(self, restore, b"signed out").url + "/health"}

    def ops(self, script, *args, now=None):
        path = [p for p in os.environ["PATH"].split(":") if ".fly" not in p]          # never the real fly
        env = {"HOME": os.path.join(self.root, "home"), "PATH": ":".join(path), "FAKE_FLY": self.fly,
               **self.addresses}
        if now:
            env["DEPLOY_NOW"] = now
        done = subprocess.run(["/bin/bash", os.path.join(self.root, "ops", script), *args], env=env,
                              capture_output=True, text=True, timeout=60)
        self.output = done.stdout + done.stderr
        self.assertNotIn(ORG, self.output.lower())                  # never printed
        return done.returncode

    def calls(self):
        try:
            with open(os.path.join(self.fly, "log")) as f:
                return [json.loads(line) for line in f]
        except FileNotFoundError:
            return []

    def sent(self):
        return [c[c.index("-s") + 1] for c in self.calls() if c[:2] == ["sprites", "exec"] and "--stdin" in c]

    def deploy(self, what="app", now="2027-01-01T12:00:00Z"):
        return self.ops("deploy.sh", what, now=now)


class Deploy(Ops):
    def test_all(self):
        self.assertEqual(self.deploy("all"), 0, self.output)
        calls = self.calls()
        self.assertEqual(calls[0], ["tests"])                       # the tests come first
        self.assertEqual(self.sent(), ["drill-agent", "demo-app", "drill-bench"])
        said = [" ".join(c) for c in calls]
        lock = next(i for i, c in enumerate(calls) if "flock" in c)
        first_send = next(i for i, c in enumerate(calls) if "--stdin" in c)
        self.assertLess(lock, first_send)
        for words in ("common.settings set model test-model-x", "common.settings set usd_in 3",
                      "common.settings set usd_out 15", "services restart -o acme-test-org drill-agent http",
                      "services restart http && /.sprite/bin/sprite-env services restart restore", "checkpoint create"):
            self.assertTrue(any(words in s for s in said), words)
        self.assertFalse(any("install.sh" in s for s in said))     # the bench has no internet
        self.assertEqual(calls[-1][:2], ["sprites", "url"])         # it ends with the check
        self.assertIn("check", self.output)

    def test_each_part(self):
        for what, sprites in (("agent", ["drill-agent"]), ("app", ["demo-app"]), ("bench", ["drill-bench"]),
                              ("check", [])):
            with self.subTest(what):
                if os.path.exists(os.path.join(self.fly, "log")):
                    os.remove(os.path.join(self.fly, "log"))
                self.assertEqual(self.deploy(what), 0, self.output)
                self.assertEqual(self.sent(), sprites)
                self.assertEqual(self.calls()[0] == ["tests"], what != "check")

    def test_prices_left_empty(self):
        self.env_file(MODEL_USD_IN="", MODEL_USD_OUT="")
        self.assertEqual(self.deploy("agent"), 0, self.output)
        said = [" ".join(c) for c in self.calls()]
        self.assertFalse(any("set usd_in" in s or "set usd_out" in s for s in said), said)   # a real price stays

    def test_never_changes_the_zone(self):
        self.assertEqual(self.deploy("all"), 0, self.output)
        self.assertFalse(any("set timezone" in " ".join(c) for c in self.calls()))     # the schedules keep theirs

    def test_files_changed_since_the_tests(self):
        for where, name in (("change_in_tests", "common/x.py"), ("change_on_lock", "ops/lib.sh"),
                            ("change_in_tests", "web/x.py")):
            with self.subTest(where=where, name=name):
                for told in ("change_in_tests", "change_on_lock", "log"):
                    if os.path.exists(os.path.join(self.fly, told)):
                        os.remove(os.path.join(self.fly, told))
                self.tell(where, os.path.join(self.root, name))
                self.assertEqual(self.deploy("all"), 1)
                self.assertEqual(self.sent(), [])
                self.assertIn("changed", self.output)

    def test_bytecode_from_the_tests_is_not_a_change(self):
        os.makedirs(os.path.join(self.root, "common", "__pycache__"))
        self.tell("change_in_tests", os.path.join(self.root, "common", "__pycache__", "x.pyc"))
        self.assertEqual(self.deploy("app"), 0, self.output)

    def test_unknown_part(self):
        for args in ([], ["everything"]):
            self.assertEqual(self.ops("deploy.sh", *args), 1)
        self.assertEqual(self.calls(), [])

    def test_no_real_organization(self):
        for org in ("", "personal"):
            self.env_file(ORG=org)
            self.assertNotEqual(self.deploy("check"), 0)
            self.assertEqual(self.calls(), [])

    def test_a_failing_test_stops_it(self):
        self.tell("tests", "1")
        self.assertEqual(self.deploy("all"), 1)
        self.assertEqual(self.calls(), [["tests"]])                 # nothing else at all
        self.assertIn("STOP", self.output)

    def test_a_running_drill_stops_it(self):
        self.tell("lock", "1")
        self.assertEqual(self.deploy("all"), 1)
        self.assertEqual(self.sent(), [])
        said = [" ".join(c) for c in self.calls()]
        self.assertFalse(any("restart" in s or "settings set" in s or "checkpoint" in s for s in said), said)
        self.assertIn("drill", self.output)

    def test_it_waits_for_the_notes_apps_lock(self):
        # a backup or a restore on demo-app holds it: new code must not land in the middle of either
        for what, waits in (("all", True), ("app", True), ("agent", False), ("bench", False)):
            with self.subTest(what):
                if os.path.exists(os.path.join(self.fly, "log")):
                    os.remove(os.path.join(self.fly, "log"))
                self.assertEqual(self.deploy(what), 0, self.output)
                calls = self.calls()
                locks = [i for i, c in enumerate(calls) if "flock" in c and "/home/sprite/rd-app.lock" in c]
                self.assertEqual(len(locks), 2 if waits else 0)         # the wait, then the restarts under it
                if waits:
                    self.assertEqual(calls[locks[0]][calls[locks[0]].index("-s") + 1], "demo-app")
                    first_send = next(i for i, c in enumerate(calls) if "--stdin" in c and "demo-app" in c)
                    self.assertLess(locks[0], first_send)
        os.remove(os.path.join(self.fly, "log"))
        self.tell("app_lock", "1")
        self.assertEqual(self.deploy("app"), 1)
        self.assertEqual(self.sent(), [])
        self.assertIn("backup or a restore", self.output)

    def test_the_lock_is_on_the_agent(self):
        self.deploy("bench")
        [lock] = [c for c in self.calls() if "flock" in c]
        self.assertEqual(lock[lock.index("-s") + 1], "drill-agent")
        self.assertIn("/home/sprite/rd-data/drill.lock", lock)

    def windows(self, zone, cases):
        self.tell("zone", zone)
        for now, allowed in cases:
            with self.subTest(zone=zone, now=now):
                if os.path.exists(os.path.join(self.fly, "log")):
                    os.remove(os.path.join(self.fly, "log"))
                code = self.deploy("app", now=now)
                self.assertEqual((code, self.sent()), (0, ["demo-app"]) if allowed else (1, []), self.output)
                if not allowed:
                    self.assertIn("STOP", self.output)
                    self.assertFalse(any("flock" in c for c in self.calls()))     # not even the lock

    def test_windows(self):
        self.windows("UTC", [("2027-01-01T01:44:59Z", True), ("2027-01-01T01:45:00Z", False),
                             ("2027-01-01T02:30:59Z", False), ("2027-01-01T02:31:00Z", True),
                             ("2027-01-01T04:44:00Z", True), ("2027-01-01T04:45:00Z", False),
                             ("2027-01-01T05:30:00Z", False), ("2027-01-01T06:45:00Z", False),
                             ("2027-01-01T06:46:00Z", True)])

    def test_windows_in_other_zones(self):
        self.windows("Pacific/Auckland", [("2027-01-01T12:44:00Z", True), ("2027-01-01T12:45:00Z", False),
                                          ("2027-01-01T04:45:00Z", True)])          # 17:45 there
        self.windows("Etc/GMT-2", [("2027-01-01T23:44:00Z", True), ("2027-01-01T23:46:00Z", False),    # across midnight
                                   ("2027-01-02T00:30:00Z", False), ("2027-01-02T00:31:00Z", True)])
        self.windows("Europe/London", [("2027-07-01T03:44:00Z", True), ("2027-07-01T03:45:00Z", False),  # summer time
                                       ("2027-07-01T05:45:00Z", False), ("2027-07-01T05:46:00Z", True),
                                       ("2027-01-01T04:44:00Z", True), ("2027-01-01T04:45:00Z", False)])

    def test_a_zone_that_cannot_be_read(self):
        for zone in ("Mars/Olympus", "../../etc/passwd"):
            self.tell("zone", zone)
            self.assertEqual(self.deploy("app"), 1)
            self.assertEqual(self.sent(), [])
        self.tell("zone", "")                                        # not set: UTC, as the drill takes it
        self.assertEqual(self.deploy("app", now="2027-01-01T05:00:00Z"), 1)
        self.assertEqual(self.deploy("app", now="2027-01-01T12:00:00Z"), 0, self.output)


class Check(Ops):
    def test_clean(self):
        url = f"http://127.0.0.1:{helpers.serve(self, web.handler('public')).server_port}"   # the real page
        helpers.use(self, {"RD_BASE": helpers.workdir(self)})
        ledger.save(leaky())
        self.tell("url", url)
        self.assertEqual(self.ops("deploy.sh", "check"), 0, self.output)

    def test_each_thing_that_must_not_be_there(self):
        for word in (ORG, ORG.upper(), "conn_box", "http://sprite.internal/x", "owner@example.com",
                     "Mail: a.b+c@mail.example.org", "heliotrope-ledger", "HELIOTROPE-LEDGER"):
            with self.subTest(word):
                self.page(f"<html>Recoverable. {word}</html>".encode())
                self.assertEqual(self.ops("deploy.sh", "check"), 1)
                self.assertIn("FAILED", self.output)

    def test_no_answer(self):
        for status in (404, 500, 302):
            with self.subTest(status):
                self.page(b"<html>Recoverable.</html>", status)
                self.assertEqual(self.ops("deploy.sh", "check"), 1)
        self.tell("url", "no address here")
        self.assertEqual(self.ops("deploy.sh", "check"), 1)
        self.tell("url", f"http://127.0.0.1:{helpers.free_port()}")      # nothing listens there
        self.assertEqual(self.ops("deploy.sh", "check"), 1)


class NewServices(Ops):
    """Slice 4: deploy.sh restarts owner and restore with the new code, and checks that both refuse a stranger."""

    def restarted(self):
        found = []
        for c in self.calls():
            if c[:3] == ["sprites", "services", "restart"]:
                found.append(c[-2:])
            elif c[:2] == ["sprites", "exec"] and "flock" in c:          # on demo-app, under its lock
                found += [[c[c.index("-s") + 1], name] for name in re.findall(r"services restart (\w+)", c[-1])]
        return found

    def test_restarts(self):
        for what, expected in (("all", [["drill-agent", "http"], ["drill-agent", "owner"], ["demo-app", "http"],
                                        ["demo-app", "restore"]]),
                               ("agent", [["drill-agent", "http"], ["drill-agent", "owner"]]),
                               ("app", [["demo-app", "http"], ["demo-app", "restore"]]), ("bench", []), ("check", [])):
            with self.subTest(what):
                if os.path.exists(os.path.join(self.fly, "log")):
                    os.remove(os.path.join(self.fly, "log"))
                self.assertEqual(self.deploy(what), 0, self.output)
                self.assertEqual(sorted(self.restarted()), sorted(expected))

    def test_the_notes_app_restarts_under_its_lock(self):
        # a backup or a restore that started between the code and the restarts would be cut short
        self.assertEqual(self.deploy("app"), 0, self.output)
        calls = self.calls()
        sent = next(i for i, c in enumerate(calls) if "--stdin" in c and "demo-app" in c)
        [held] = [i for i, c in enumerate(calls) if "/home/sprite/rd-app.lock" in c and i > sent]
        self.assertEqual(calls[held][calls[held].index("-s") + 1], "demo-app")
        self.assertEqual(calls[held][calls[held].index("--") + 1:], [
            "flock", "-w", "3600", "/home/sprite/rd-app.lock", "sh", "-c",
            "/.sprite/bin/sprite-env services restart http && /.sprite/bin/sprite-env services restart restore"])
        self.assertFalse(any(c[:3] == ["sprites", "services", "restart"] and "demo-app" in c for c in calls))
        [answered] = [i for i, c in enumerate(calls) if "http://127.0.0.1:8080/healthz" in " ".join(c)]
        self.assertGreater(answered, held)
        self.assertIn("http://127.0.0.1:8090/health", " ".join(calls[answered]))
        self.assertEqual(calls[answered][calls[answered].index("-s") + 1], "demo-app")

    def test_the_notes_app_must_answer_after_the_restarts(self):
        # the exit code of sprite-env services says nothing: only an answer does
        self.tell("app_health", "1")
        self.assertEqual(self.deploy("app"), 1)
        self.assertIn("did not answer", self.output)
        self.assertFalse(any(c[:2] == ["sprites", "url"] for c in self.calls()))        # no check after it

    def test_both_refuse_a_stranger(self):
        self.assertEqual(self.ops("deploy.sh", "check"), 0, self.output)
        for owner, restore in ((200, 401), (401, 200), (302, 401), (401, 403), (404, 401)):
            with self.subTest(owner=owner, restore=restore):
                self.signed_out(owner, restore)
                self.assertEqual(self.ops("deploy.sh", "check"), 1)
                self.assertIn("FAILED", self.output)

    def test_no_answer_is_no_refusal(self):
        self.addresses["DEPLOY_RESTORE_URL"] = f"http://127.0.0.1:{helpers.free_port()}/health"    # nothing there
        self.assertEqual(self.ops("deploy.sh", "check"), 1)
        self.assertIn("FAILED", self.output)


class Schedules(Ops):
    def test_the_zone_must_match_config(self):
        for zone in ("Europe/London", "utc"):
            with self.subTest(zone):
                self.tell("zone", zone)                              # config.json on drill-agent says another zone
                self.assertNotEqual(self.ops("create.sh", "schedules"), 0)
                self.assertEqual([c for c in self.calls() if "create" in c], [])
                self.assertIn("common.settings set timezone", self.output)       # how to put it in step

    def test_the_zone_cannot_be_read(self):
        self.tell("zone_fails", "1")
        self.assertNotEqual(self.ops("create.sh", "schedules"), 0)
        self.assertEqual([c for c in self.calls() if "create" in c], [])

    def test_an_unset_zone_is_utc(self):
        self.tell("zone", "")
        self.assertEqual(self.ops("create.sh", "schedules"), 0, self.output)
        self.assertEqual(len([c for c in self.calls() if "create" in c]), 3)
        self.env_file(TZ_NAME="Europe/London")
        self.assertNotEqual(self.ops("create.sh", "schedules"), 0)

    def test_the_zone_in_step(self):
        self.env_file(TZ_NAME="Europe/London")
        self.tell("zone", "Europe/London")
        self.assertEqual(self.ops("create.sh", "schedules"), 0, self.output)
        made = [c for c in self.calls() if "create" in c]
        self.assertEqual([c[c.index("--timezone") + 1] for c in made], ["Europe/London"] * 3)

    def command(self, sprite, name, cron, timeout, run):
        return ["sprites", "automations", "create", "-o", ORG, sprite, name, "--cron", cron, "--timezone", "UTC",
                "--exec", "--after", "sleep_if_woken", "--timeout", timeout, "--paused", "--", "/bin/sh", "-c", run]

    def test_the_three_paused_schedules(self):
        self.assertEqual(self.ops("create.sh", "schedules"), 0, self.output)
        made = [c for c in self.calls() if c[:3] == ["sprites", "automations", "create"]]
        self.assertEqual(made, [
            self.command("demo-app", "backup", "0 2 * * *", "30m",
                         "cd /home/sprite/rd && exec python3 -m app.backup >> /home/sprite/backup.log 2>&1"),
            self.command("drill-agent", "nightly", "0 5 * * *", "55m",
                         "cd /home/sprite/rd && exec python3 -m agent.night --kind nightly "
                         ">> /home/sprite/rd-data/night.log 2>&1"),
            self.command("drill-agent", "second-chance", "7 6 * * *", "55m",
                         "cd /home/sprite/rd && exec python3 -m agent.night --kind second_chance "
                         ">> /home/sprite/rd-data/night.log 2>&1")])
        self.assertFalse(any(c[:2] in (["sprites", "create"], ["sprites", "spend-limit"], ["sprites", "grants"])
                             for c in self.calls()))               # only the schedules

    def test_safe_to_run_again(self):
        self.tell("schedules", "0")                                 # they exist
        self.assertEqual(self.ops("create.sh", "schedules"), 0, self.output)
        self.assertEqual([c for c in self.calls() if "create" in c], [])

    def test_needs_the_zone(self):
        self.env_file(TZ_NAME="")
        self.assertNotEqual(self.ops("create.sh", "schedules"), 0)
        self.assertEqual([c for c in self.calls() if "create" in c], [])


# Slice 7: the page as a browser shows it, from headless Chrome (helpers.chrome).
CONFIG = {"timezone": "UTC", "backup_at": "02:00", "drill_at": "05:00"}
SERVING = threading.Lock()              # settings.BASE and settings.now are set for one request at a time
ORDER = ("brand", "intro", "overdue", "planted", "when", "headline", "loss", "newest", "compare", "sub", "explanation",
         "checks-title", "findings", "checks", "app", "photos", "stages-title", "stages", "replay", "report",
         "nights-title", "nights", "next", "how", "code")                        # decision 3, from the top
FRAME = """<!DOCTYPE html><html><body>
<iframe src="/" style="width:320px;height:700px;border:0"></iframe>
<iframe src="/" style="width:390px;height:700px;border:0"></iframe>
<p id="widths"></p>
<script>
  onload = () => setTimeout(() => {
    document.getElementById("widths").textContent = JSON.stringify([...document.querySelectorAll("iframe")].map(
      (f) => [f.clientWidth, f.contentDocument.documentElement.scrollWidth,
              f.contentDocument.getElementById("headline").textContent]));
  }, 1000);
</script></body></html>"""
EXPLAINED = "The file stops partway through your notes, so the database can't finish loading."


USUAL_CHROMES = ("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",      # as in tests/run.sh
                 "/Applications/Chromium.app/Contents/MacOS/Chromium", "/usr/bin/google-chrome",
                 "/usr/bin/google-chrome-stable", "/usr/bin/chromium", "/usr/bin/chromium-browser")


class Dom(html.parser.HTMLParser):
    """The page as Chrome left it: each element's tag, attributes, parent and children."""
    VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}

    def __init__(self, text):
        super().__init__(convert_charrefs=True)
        self.root = self.at = {"tag": "#root", "attrs": {}, "kids": [], "parent": None}
        self.all = []
        self.feed(text)

    def handle_starttag(self, tag, attrs):
        element = {"tag": tag, "attrs": dict(attrs), "kids": [], "parent": self.at}
        self.at["kids"].append(element)
        self.all.append(element)
        if tag not in self.VOID:
            self.at = element

    def handle_endtag(self, tag):
        node = self.at
        while node is not self.root and node["tag"] != tag:
            node = node["parent"]
        if node is not self.root:
            self.at = node["parent"]

    def handle_data(self, data):
        self.at["kids"].append(data)

    def find(self, id):
        found = [e for e in self.all if e["attrs"].get("id") == id]
        if len(found) != 1:
            raise AssertionError(f"{len(found)} elements with the ID {id}")
        return found[0]

    def hidden(self, element):
        while element is not None:
            if "hidden" in element["attrs"] or element["tag"] in ("head", "script", "style"):
                return True
            element = element["parent"]
        return False

    def text(self, element):
        """What a reader sees of ELEMENT, spaces squeezed: nothing if it is hidden."""
        def walk(node):
            if isinstance(node, str):
                return node
            if "hidden" in node["attrs"] or node["tag"] in ("head", "script", "style"):
                return " "
            return " ".join(walk(k) for k in node["kids"])
        return "" if self.hidden(element) else " ".join(walk(element).split())

    def shown(self, id):
        return self.text(self.find(id))

    def visible(self):
        return self.text(self.root)


def _folder(test, *runs, config=CONFIG):
    """A folder for one state: config.json and these runs."""
    base = helpers.workdir(test)
    with mock.patch.object(settings, "BASE", base):
        settings.write_json(settings.config_path(), config)
        for run in runs:
            ledger.save(run)
    return base


def _server(test, base=None, mode="public", state=None, now=NOW):
    """The real page, on BASE's records at NOW, or with STATE as its /api/state. /frame holds it twice, 320 and 390 px
    wide."""
    base = base or _folder(test)
    with mock.patch.object(settings, "BASE", base):
        real = web.handler(mode)

    class Handler(real):
        def do_GET(self):
            if self.path == "/frame":
                return self._send(200, FRAME, {"Content-Type": "text/html; charset=utf-8"})
            if state is not None and self.path == "/api/state":
                return self._answer(200, state)
            with SERVING, mock.patch.object(settings, "BASE", base), mock.patch.object(settings, "now", return_value=now):
                super().do_GET()

        def log_message(self, *args):
            pass
    return f"http://127.0.0.1:{helpers.serve(test, Handler).server_port}"


def _shown(urls, env=None):
    """{name: Dom} of each URL in Chrome, four at a time."""
    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        pages = dict(zip(urls, pool.map(lambda url: helpers.chrome(url, env), urls.values())))
    return {name: Dom(page) for name, page in pages.items()}


def _state(base, now=NOW):
    """The /api/state of BASE's records at NOW, worked out here."""
    with mock.patch.object(settings, "BASE", base), mock.patch.object(settings, "now", return_value=now):
        return web.state()


def good(**change):
    """A night that ran by itself, with the usual checks and the photo files."""
    run = record(**{"kind": "nightly", "recover_seconds": 1.7, **change})
    run["attempts"][0]["usual_check"] = {"list_exit": 0}
    run["attempts"][0]["checks"][5] = check("photo_files", "pass", expected=20, actual=20)
    return run


def looks_wrong(**change):
    run = good(**{"verdict": "looks_wrong", "reason": "looks_wrong", "recover_seconds": None,
                  "findings": ["Note text: 0% blank before, 92% now."], **change})
    run["attempts"][0]["checks"][7] = check("looks_like_last_proven", "fail")
    return run


def broken(**change):
    return View.broken(None, **change)


class Browser(unittest.TestCase):
    def test_chrome(self):
        made = []

        def mkdtemp(real=tempfile.mkdtemp):
            made.append(real())
            return made[-1]

        class Page(helpers.Quiet):
            def do_GET(self):
                self.send(200, b'<p id="a">before</p><script>fetch("/x").then(() => '
                               b'document.getElementById("a").textContent = "after")</script>')
        url = f"http://127.0.0.1:{helpers.serve(self, Page).server_port}/"
        with mock.patch.object(helpers.tempfile, "mkdtemp", mkdtemp):
            self.assertEqual(Dom(helpers.chrome(url)).shown("a"), "after")      # the DOM once the script ran
        self.assertEqual(len(made), 1)
        self.assertFalse(os.path.exists(made[0]))                               # the fresh profile is removed

    def test_chrome_fails_clearly(self):
        """On an error or a timeout, the Chrome started here is ended with everything it started, and the error
        ends with what it said last."""
        folder = helpers.workdir(self)
        for how, end, timeout in (("error", "exit 3", 30), ("timeout", "sleep 30", 2)):
            with self.subTest(how=how):
                left = os.path.join(folder, how)
                fake = helpers.fake(folder, f"chrome-{how}", f"sleep 30 > /dev/null 2>&1 &\necho $! > {left}\n"
                                    f"echo 'early words' >&2\necho 'the last words' >&2\n{end}")
                with mock.patch.dict(os.environ, {"RD_TEST_CHROME": fake}):
                    with self.assertRaises(AssertionError) as raised:
                        helpers.chrome("http://127.0.0.1:9/", timeout=timeout)
                self.assertTrue(str(raised.exception).rstrip().endswith("the last words"), raised.exception)
                with open(left) as f:
                    child = int(f.read())
                for _ in range(50):                                              # the child it started is gone too
                    if subprocess.run(["ps", "-p", str(child), "-o", "stat="], capture_output=True,
                                      text=True).stdout.strip() in ("", "Z"):
                        break
                    time.sleep(0.1)
                else:
                    self.fail(f"{how}: the child {child} is still running")

    def test_run_sh_finds_chrome(self):
        self.assertTrue(os.access(os.environ.get("RD_TEST_CHROME", ""), os.X_OK))
        root = helpers.workdir(self)
        for folder in ("tests", ".tools"):
            os.makedirs(os.path.join(root, folder))
        shutil.copy(os.path.join(helpers.ROOT, "tests", "run.sh"), os.path.join(root, "tests", "run.sh"))
        helpers.fake(os.path.join(root, ".tools"), "memos", "echo 26.11.3")
        with open(os.path.join(root, "probe.py"), "w") as f:
            f.write('import os\nprint("chrome=" + os.environ["RD_TEST_CHROME"])\n')
        mine = helpers.fake(root, "my-chrome", "exit 0")
        usual = any(os.path.isfile(c) and os.access(c, os.X_OK) for c in USUAL_CHROMES)
        for given, found in ((mine, mine), (os.path.join(root, "nothing"), None)):
            env = {**os.environ, "RD_TEST_CHROME": given}
            done = subprocess.run(["bash", os.path.join(root, "tests", "run.sh"), "probe"], env=env, capture_output=True,
                                  text=True, timeout=60)
            said = re.search(r"^chrome=(.*)$", done.stdout, re.M)
            if found or usual:
                self.assertIsNotNone(said, done.stdout + done.stderr)
            if found:
                self.assertEqual(said[1], found)                                 # the one given comes first
            elif usual:
                self.assertNotEqual(said[1], given)                              # else one in the usual places
                self.assertTrue(os.access(said[1], os.X_OK), said[1])
            else:                                                                # Chrome only through RD_TEST_CHROME
                self.assertIsNone(said, done.stdout)
                self.assertNotEqual(done.returncode, 0)
                self.assertIn("STOP: Chrome was not found", done.stderr)


class Shown(unittest.TestCase):
    """What a visitor sees once the page's script ran."""

    def assert_order(self, dom):
        """The shown parts are in the order of decision 3."""
        at = {e["attrs"].get("id"): i for i, e in enumerate(dom.all)}
        self.assertEqual(sorted(ORDER, key=lambda id: at[id]), list(ORDER))

    def assert_headings_say_something(self, dom):
        for e in dom.all:
            if e["tag"] in ("h1", "h2", "h3") and not dom.hidden(e):
                self.assertTrue(dom.text(e), e["attrs"])

    def test_no_runs(self):
        dom = _shown({"none": _server(self)})["none"]
        self.assertEqual(dom.shown("headline"), "Nothing has been tested yet.")
        self.assertEqual(dom.shown("brand"), "Restore Drill")
        self.assertEqual(dom.find("brand")["tag"], "p")
        self.assertTrue(dom.shown("intro").startswith("Every night, this takes the newest backup of a notes app, "))
        self.assertTrue(dom.shown("how").startswith("How it works"))
        self.assert_headings_say_something(dom)
        for id in ("compare", "when", "loss", "newest", "sub", "checks-title", "nights-title", "explanation"):
            self.assertEqual(dom.shown(id), "", id)
        self.assertNotIn("Latest drill", dom.visible())
        self.assertEqual(dom.shown("next"), "Next drill: 1 Jan 2027, 06:07 UTC.")
        self.assert_order(dom)

    def test_a_drill_is_running(self):
        running = {"run_id": "2027-01-01T060000Z", "state": "running", "verdict": None, "reason": None,
                   "started_at": "2027-01-01T06:00:00Z", "finished_at": None, "headline": None}
        doms = _shown({"after": _server(self, _folder(self, record(), record(**running))),
                       "only": _server(self, _folder(self, record(**running)))})
        self.assertEqual(doms["after"].shown("headline"), "Recoverable. Photos not opened.")
        self.assertEqual(doms["after"].shown("when"), "Latest drill: 1 Jan 2027, 05:00 UTC, started by hand.")
        self.assertEqual(doms["only"].shown("headline"), "Nothing has been tested yet.")

    def test_the_five_verdicts(self):
        runs = {"recoverable": good(), "plain": record(), "looks_wrong": looks_wrong(), "broken": broken(),
                "no_backup": record(verdict="no_backup", reason="none_arrived", attempts=[], backup_id=None,
                                    recover_seconds=None),
                "not_tested": record(verdict="not_tested", reason="box_unavailable", attempts=[], backup_id=None,
                                     recover_seconds=None, last_proven={"unreadable": True})}
        doms = _shown({name: _server(self, _folder(self, run)) for name, run in runs.items()})
        expected = {   # headline, class, loss, last good backup, the columns' second half or #sub
            "recoverable": ("Recoverable. Photos not opened.", "pass", "If the app broke now, you'd lose at most 4 hours.",
                            "The last good backup is from 1 Jan 2027, 02:00 UTC.",
                            "Recoverable. 240 notes expected, 240 came back. Restored in 1.7 seconds.", ""),
            "plain": ("Recoverable. Photos not opened.", "pass", "If the app broke now, you'd lose at most 4 hours.",
                      "The last good backup is from 1 Jan 2027, 02:00 UTC.", None,
                      "Restored in 1.6 seconds. 240 of 240 notes came back."),
            "looks_wrong": ("Restores, but looks wrong. It does not look like the last good backup.", "fail",
                            "If the app broke now, you'd lose at most 4 hours.",
                            "Restore uses the backup from 1 Jan 2027, 02:00 UTC.",
                            "Restores, but looks wrong. 240 notes expected, 240 came back.", ""),
            "broken": ("Broken. The newest backup does not restore. The newest one that works is from 31 Dec, 02:00 UTC.",
                       "fail", "If the app broke now, you'd lose at most 28 hours.",
                       "The last good backup is from 31 Dec 2026, 02:00 UTC.",
                       "Broken. 240 notes expected, 0 came back.", ""),
            "no_backup": ("No backup arrived.", "fail", "If the app broke now, you'd lose at most 4 hours.",
                          "The last good backup is from 1 Jan 2027, 02:00 UTC.", None, ""),
            "not_tested": ("Not tested. Box could not be reached.", "error",
                           "The record of the last good backup could not be read.", "", None, "")}
        for name, (headline, kind, loss, newest, found, sub) in expected.items():
            with self.subTest(name):
                dom = doms[name]
                self.assertEqual(dom.shown("headline"), headline)
                self.assertEqual(dom.find("headline")["attrs"].get("class"), kind)
                self.assertEqual(dom.shown("loss"), loss)
                self.assertEqual(dom.visible().count(loss), 1)                  # never said twice
                self.assertEqual(dom.shown("newest"), newest)
                self.assertEqual(dom.shown("sub"), sub)
                if found is None:
                    self.assertEqual(dom.shown("compare"), "")
                else:
                    self.assertEqual(dom.shown("compare"),
                                     "What the usual checks said The backup job said finished File in Box yes "
                                     "Quick look (pg_restore --list) fine What we found when we restored it " + found)
                self.assert_order(dom)
                self.assert_headings_say_something(dom)
        self.assertEqual(doms["recoverable"].shown("checks-title"), "What we checked")
        self.assertIn("Row counts match yes", doms["recoverable"].shown("checks"))
        self.assertEqual(doms["recoverable"].shown("photos"),
                         "20 of 20 photo files are in the backup and undamaged. Not opened in the app.")
        self.assertEqual(doms["recoverable"].shown("app"),
                         "The app opens and shows 240 of 240 notes and comments.")                  # slice 8
        self.assertEqual(doms["broken"].shown("app"), "")
        self.assertEqual(doms["recoverable"].shown("stages-title"), "How long each step took")    # slice 11
        self.assertEqual(doms["recoverable"].shown("stages"),
                         "download 0.5 s wipe 3.1 s restore 0.4 s photos 0.1 s checks 0.6 s")
        self.assertEqual(doms["broken"].shown("checks"), "The database restores no")
        self.assertEqual(doms["looks_wrong"].shown("findings"), "Note text: 0% blank before, 92% now.")
        self.assertEqual(doms["recoverable"].shown("findings"), "")
        for name in ("no_backup", "not_tested"):
            self.assertEqual(doms[name].shown("checks-title"), "", name)       # no checks: no heading
        self.assertEqual(doms["recoverable"].shown("nights-title"), "Nights it ran by itself")
        self.assertEqual(doms["recoverable"].shown("nights"), "1 Jan 2027, 05:00 UTC Recoverable. Photos not opened.")
        self.assertEqual(doms["recoverable"].shown("next"), "Next drill: 2 Jan 2027, 05:00 UTC.")
        self.assertEqual(doms["plain"].shown("nights-title"), "")                 # started by hand: not a night

    def test_planted_overdue_explanation_report_and_the_last_good_backup(self):
        late = NOW + dt.timedelta(hours=26)
        runs = {"planted": good(planted="cut_off"), "plain": good(),
                "explained": broken(explanation={"text": EXPLAINED}),
                "unavailable": broken(explanation={"text": None}), "none": broken(explanation=None),
                "report": good(report_saved=False),
                "never": record(verdict="not_tested", reason="wipe_not_proven", last_proven=None),
                "gone": record(verdict="not_tested", reason="wipe_not_proven", last_proven={"unusable": True})}
        urls = {name: _server(self, _folder(self, run)) for name, run in runs.items()}
        doms = _shown({**urls, "overdue": _server(self, _folder(self, good()), now=late)})
        self.assertEqual(doms["planted"].shown("planted"), "Planted by us for the demo")
        self.assertEqual(doms["plain"].shown("planted"), "")
        self.assertEqual(doms["overdue"].shown("overdue"),
                         "The drill is overdue: no scheduled drill has run for more than a day.")
        self.assertEqual(doms["plain"].shown("overdue"), "")
        self.assertEqual(doms["explained"].shown("explanation"),
                         EXPLAINED + " Written by an AI model. Code decided the verdict.")
        self.assertEqual(doms["unavailable"].shown("explanation"), "Explanation unavailable.")
        self.assertEqual(doms["none"].shown("explanation"), "")
        self.assertEqual(doms["report"].shown("report"), "Report not saved yet.")
        self.assertEqual(doms["plain"].shown("report"), "")
        for name, loss in (("never", "No backup has been proven yet."),
                           ("gone", "The last good backup is gone from Box or damaged there.")):
            self.assertEqual((doms[name].shown("loss"), doms[name].shown("newest")), (loss, ""), name)
            self.assertEqual(doms[name].visible().count(loss), 1, name)
        for dom in doms.values():
            self.assert_order(dom)

    def test_who_started_it_times_and_seconds(self):
        base = _folder(self, good())
        nameless = {**_state(base), "kind": None}
        urls = {kind: _server(self, _folder(self, good(kind=kind))) for kind in ("manual", "nightly", "second_chance")}
        at = lambda t: {"run_id": t.replace(":", "")[:-3] + "02Z", "started_at": t[:-3] + "02Z", "finished_at": t[:-3] + "49Z"}
        late = {kind: _server(self, _folder(self, good(kind=kind, **at("2026-12-31T21:40:00Z"))))
                for kind in ("nightly", "second_chance")}                        # scheduled kinds, started by hand
        later = dt.datetime(2027, 1, 1, 6, 7, 49, tzinfo=dt.timezone.utc)
        urls |= {"late_nightly": late["nightly"], "late_second_chance": late["second_chance"],
                 "second_at_0607": _server(self, _folder(self, good(kind="second_chance", **at("2027-01-01T06:07:00Z"))),
                                           now=later)}
        urls |= {"nameless": _server(self, state=nameless), "fast": _server(self, _folder(self, good(recover_seconds=0.04))),
                 "fast_sub": _server(self, _folder(self, record(recover_seconds=0.04))),
                 "unmeasured": _server(self, _folder(self, good(recover_seconds=None)))}
        doms = _shown(urls)
        for kind, end in (("manual", ", started by hand."), ("nightly", ", ran by itself."),
                          ("second_chance", ", ran by itself, second try of the night."), ("nameless", ".")):
            self.assertEqual(doms[kind].shown("when"), "Latest drill: 1 Jan 2027, 05:00 UTC" + end, kind)
        for name in ("late_nightly", "late_second_chance"):
            self.assertEqual(doms[name].shown("when"), "Latest drill: 31 Dec 2026, 21:40 UTC.", name)
        self.assertEqual(doms["second_at_0607"].shown("when"),
                         "Latest drill: 1 Jan 2027, 06:07 UTC, ran by itself, second try of the night.")
        self.assertIn("Restored in under 0.1 seconds.", doms["fast"].shown("compare"))
        self.assertEqual(doms["fast_sub"].shown("sub"), "Restored in under 0.1 seconds. 240 of 240 notes came back.")
        self.assertNotIn("Restored", doms["unmeasured"].visible())
        self.assertIn("240 notes expected, 240 came back.", doms["unmeasured"].shown("compare"))
        far = _shown({"zone": urls["nightly"]}, {"TZ": "Pacific/Auckland", "LANG": "de_DE.UTF-8"})["zone"]
        for id in ("when", "newest", "nights", "next"):                          # UTC whatever the visitor's zone
            self.assertEqual(far.shown(id), doms["nightly"].shown(id), id)
        self.assertEqual(broken()["last_proven"]["taken_at"], "2026-12-31T02:00:03Z")

    def test_the_app_line(self):
        # slice 8: from the app_opens check's two numbers only; without them, nothing
        state = _state(_folder(self, good()))
        doms = _shown({"equal": _server(self, state=state),
                       "different": _server(self, state={**state, "app_notes_shown": 238}),
                       "none": _server(self, state={**state, "app_notes_expected": None, "app_notes_shown": None})})
        self.assertEqual(doms["equal"].shown("app"), "The app opens and shows 240 of 240 notes and comments.")
        self.assertEqual(doms["different"].shown("app"), "The app shows 238 of 240 notes and comments.")
        self.assertEqual(doms["none"].shown("app"), "")
        self.assertIn("Not opened in the app.", doms["equal"].shown("photos"))          # until slice 9
        self.assertIn("Code checks that every table has as many rows as when the backup was made, that every photo "
                      "file is unchanged, and that the app opens on the restored copy and lists its notes. Then it "
                      "decides the verdict.", doms["equal"].shown("how"))
        for dom in doms.values():
            self.assert_order(dom)

    def test_what_is_not_measured_is_not_shown(self):
        columns = _state(_folder(self, good()))
        plain = {**columns, "usual_checks": []}
        gone = {"notes_expected": ("notes expected", "notes came back"), "notes_restored": ("notes expected", "came back"),
                "photos_expected": ("photo files",), "photos_found": ("photo files",), "recover_seconds": ("Restored",),
                "app_notes_expected": ("The app opens and shows", "The app shows"),
                "app_notes_shown": ("The app opens and shows", "The app shows"),
                "finished_at": ("Latest drill",), "stages": ("How long each step took",), "next_run_at": ("Next drill",)}
        urls = {}
        for field in gone:
            for name, state in (("columns", columns), ("plain", plain)):
                urls[(field, name, "null")] = _server(self, state={**state, field: None})
                urls[(field, name, "missing")] = _server(self, state={k: v for k, v in state.items() if k != field})
        urls[("stages", "columns", "empty")] = _server(self, state={**columns, "stages": []})
        for (field, name, how), dom in _shown(urls).items():
            with self.subTest(field=field, name=name, how=how):
                seen = dom.visible()
                for word in ("null", "undefined", "NaN", "[object"):
                    self.assertNotIn(word, seen)
                for words in gone[field]:
                    self.assertNotIn(words, seen)
                self.assertNotRegex(seen, r"\s[.,:]|[:,]\s*[.,·]|\(\s*\)|\b(?:of|from|in|at)\.")   # no half sentence
                self.assertEqual(dom.shown("headline"), "Recoverable. Photos not opened.")

    def test_values_from_the_state_are_only_text(self):
        def bold(value):
            if isinstance(value, str):
                return f"<b>{value}</b>"
            if isinstance(value, list):
                return [bold(v) for v in value]
            if isinstance(value, dict):
                return {k: bold(v) for k, v in value.items()}
            return value
        state = _state(_folder(self, looks_wrong(explanation={"text": EXPLAINED})))
        self.assertTrue(state["explanation"] and state["findings"] and state["nights"])
        dom = _shown({"bold": _server(self, state=bold(state))})["bold"]
        self.assertEqual([e for e in dom.all if e["tag"] == "b"], [])
        for id in ("headline", "loss", "explanation-text", "findings", "checks", "usual"):
            self.assertIn("<b>", dom.shown(id), id)

    def test_no_sideways_scrolling(self):
        name = "a" * 63                                          # the longest name a finding may hold
        nights = [{"time": "2027-01-28T06:07:01Z", "verdict": "bad", "kind": "second_chance"}] * 30
        state = {**_state(_folder(self, looks_wrong())),
                 "headline": "Not tested. The last good backup failed too, so the test machine is the likelier fault. "
                             "We couldn't check older backups tonight.",
                 "loss_text": "If the app broke now, you'd lose at most 10000 hours.",
                 "findings": [f"Column {name}.{name} has another type.", f"Blank values in attachment.{name}: 100% "
                              "before, 100% now.", "Notes and comments: 1000000000 in the last good backup, none now."],
                 "explanation": {"text": " ".join(["Unrecognisable"] * 30 + ["photos"] * 30)},
                 "checks": [{"label": label, "status": "error"} for label in web.LABELS.values()],
                 "stages": [{"name": s, "seconds": 12345.6} for s, _ in web.STAGES], "nights": nights,
                 "photos_found": 1000000, "photos_expected": 1000000, "notes_expected": 1000000000,
                 "app_notes_expected": 1000000000, "app_notes_shown": 999999999,
                 "notes_restored": 1000000000, "report_saved": False, "overdue": True, "planted": True}
        doms = _shown({mode: _server(self, mode=mode, state=state) + "/frame" for mode in ("public", "owner")})
        for mode, dom in doms.items():
            widths = json.loads(dom.shown("widths"))
            self.assertEqual([w[0] for w in widths], [320, 390], mode)
            for width, scrolled, headline in widths:
                self.assertEqual(headline, state["headline"], (mode, width))    # the long state was shown
                self.assertLessEqual(scrolled, width, (mode, width))

    def test_the_owner_page(self):
        base = _folder(self, broken(explanation={"text": EXPLAINED}))
        doms = _shown({mode: _server(self, base, mode) for mode in ("public", "owner")})
        owner, public = doms["owner"], doms["public"]
        for id in ("restore-button", "drill-button", "type-name"):
            self.assertFalse(owner.hidden(owner.find(id)), id)
        for id in ORDER:
            self.assertEqual(owner.shown(id), public.shown(id), id)                # everything above, as on the public one
        self.assertTrue(public.shown("headline").startswith("Broken."))
        self.assertEqual([e for e in public.all if e["tag"] in ("button", "input", "form")], [])
        for dom in doms.values():
            body = next(e for e in dom.all if e["tag"] == "body")
            self.assertEqual({k["tag"] for k in body["kids"] if isinstance(k, dict)} - {"script"}, {"main"})


class Looks(unittest.TestCase):
    """The page's own HTML and CSS."""

    def setUp(self):
        with open(web.PAGE) as f:
            self.page = f.read()
        self.style = re.search(r"<style>(.*?)</style>", self.page, re.S)[1]

    @staticmethod
    def contrast(a, b):
        def luminance(colour):
            parts = [int(colour[i:i + 2], 16) / 255 for i in (1, 3, 5)]
            r, g, b = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in parts]
            return 0.2126 * r + 0.7152 * g + 0.0722 * b
        light, dark = sorted((luminance(a), luminance(b)), reverse=True)
        return (light + 0.05) / (dark + 0.05)

    def test_contrast(self):
        palette = {name: (light, dark) for name, light, dark in
                   re.findall(r"--([\w-]+):\s*light-dark\((#[0-9a-f]{6}),\s*(#[0-9a-f]{6})\)", self.style)}
        self.assertGreaterEqual(len(palette), 5)
        self.assertEqual(len(re.findall(r"#[0-9a-fA-F]{3,8}\b", self.style)), 2 * len(palette))   # no other colour
        for other in ("rgb", "hsl", "opacity", "filter"):
            self.assertNotIn(other, self.style)

        def colour(value):
            found = re.fullmatch(r"var\(--([\w-]+)\)", value.strip())
            self.assertIsNotNone(found, value)
            return palette[found[1]]
        checked = 0
        for selector, body in re.findall(r"([^{}]+)\{([^{}]*)\}", self.style):
            rules = dict((k.strip(), v.strip()) for k, v in re.findall(r"([\w-]+)\s*:\s*([^;]+)", body))
            if "color" not in rules:
                continue
            ground = rules.get("background") or rules.get("background-color") or "var(--bg)"
            for side in (0, 1):
                ratio = self.contrast(colour(rules["color"])[side], colour(ground)[side])
                self.assertGreaterEqual(ratio, 4.5, (selector.strip(), ("light", "dark")[side]))
            checked += 1
        self.assertGreaterEqual(checked, 6)
        self.assertRegex(self.style, r"body\s*\{[^}]*background:\s*var\(--bg\)")
        self.assertRegex(self.style, r"color-scheme:\s*light dark")

    def test_focus_and_structure(self):
        focus = re.search(r"([^{}]*:focus-visible[^{}]*)\{([^}]*)\}", self.style)
        self.assertIsNotNone(focus)
        for element in ("a", "button", "input"):
            self.assertRegex(focus[1], rf"(^|[\s,]){element}:focus-visible")
        self.assertIn("outline", focus[2])
        self.assertEqual(self.page.count("<main"), 1)
        self.assertEqual(self.page.count("<h1"), 1)
        self.assertIn('<html lang="en">', self.page)
        self.assertIn('<meta name="viewport" content="width=device-width, initial-scale=1">', self.page)
        for name in ('name="description"', 'property="og:title"', 'property="og:description"'):
            self.assertRegex(self.page, rf'<meta {name} content="[^"{{}}]{{10,}}">')
        self.assertIn('<meta property="og:image" content="https://drill-agent-canvb.sprites.app/preview.png">',
                      self.page)                                                   # slice 11: a picture now

    def test_how_it_works(self):
        with open(os.path.join(helpers.ROOT, "ops", "create.sh")) as f:
            crons = dict(re.findall(r"make_schedule \S+ (\S+) '(\d+ \d+) \* \* \*'", f.read()))
        at = {name: f"{int(cron.split()[1]):02d}:{int(cron.split()[0]):02d}" for name, cron in crons.items()}
        self.assertEqual(set(at), {"backup", "nightly", "second-chance"})
        how = re.search(r'<section id="how">(.*?)</section>', self.page, re.S)[1]
        self.assertEqual(len(re.findall(r"<li>", how)), 4)
        self.assertIn(f"At {at['backup']} UTC the app's own backup job sends the notes and photos to Box.", how)
        self.assertIn(f"At {at['nightly']} UTC a second computer wipes a third one", how)
        self.assertEqual(sorted(re.findall(r"\d\d:\d\d", how)), sorted([at["backup"], at["nightly"]]))
        said = " ".join(how.split())
        self.assertIn("Code checks that every table has as many rows as when the backup was made, that every photo "
                      "file is unchanged, and that the app opens on the restored copy and lists its notes. Then it "
                      "decides the verdict. An AI model only explains a bad night in plain words.", said)   # slice 8
        self.assertIn("When we damage a backup on purpose, this page says “Planted by us”.", said)

    def test_the_link_and_nothing_from_outside(self):
        self.assertIn('<a id="code" href="https://github.com/samarthaadi/restore-drill">See the code on GitHub</a>',
                      self.page)
        self.assertEqual(re.findall(r"https?://[^\s\"'<>]+", self.page),
                         ["https://drill-agent-canvb.sprites.app/preview.png",     # slice 11: only named, never loaded
                          "https://github.com/samarthaadi/restore-drill"])
        for loads in ("src=", "<link", "@import", "url(", "@font-face"):
            self.assertNotIn(loads, self.page)


class WithoutJavaScript(unittest.TestCase):
    def test_decision_10(self):
        base = _folder(self, broken(kind="nightly", planted="cut_off", explanation={"text": EXPLAINED}))
        url = _server(self, base, now=NOW + dt.timedelta(hours=26))
        dom = Dom(helpers.get(url + "/")[1].decode())                          # as sent: no script has run
        seen = dom.visible()
        for words in ("Restore Drill", "Every night, this takes the newest backup", "Planted by us for the demo",
                      "The drill is overdue", "Broken. The newest backup does not restore.", EXPLAINED, "How it works",
                      "See the code on GitHub", "The notes are sample notes, made for this demo."):
            self.assertIn(words, seen)
        Shown.assert_headings_say_something(self, dom)


PRESS = """<!DOCTYPE html><html><body>
<iframe src="/" style="width:390px;height:900px;border:0"></iframe>
<p id="said"></p>
<script>
  // Types REASON, presses "This is expected" at 0.5 s, and keeps what the part says at 1 s and at 4 s.
  const reason = %s, said = [];
  onload = () => {
    const page = document.querySelector("iframe").contentDocument;
    setTimeout(() => { page.getElementById("reason").value = reason; page.getElementById("accept-button").click(); }, 500);
    setTimeout(() => said.push(page.getElementById("accept-said").textContent), 1000);
    setTimeout(() => {
      said.push(page.getElementById("accept-said").textContent);
      document.getElementById("said").textContent = JSON.stringify(said);
    }, 4000);
  };
</script></body></html>"""
PART = ("Accept this change Did you make this change yourself? Then accept it. Restore will use this backup, and later "
        "backups are compared with it. Reason: This is expected")


class AcceptPart(unittest.TestCase):
    """Slice 10, in Chrome: the line under the headline, and the owner's part "Accept this change"."""

    def test_the_line_and_when_the_part_is_shown(self):
        runs = {"looks_wrong": looks_wrong(), "planted": looks_wrong(planted="PLANTED.txt"),
                "photos": looks_wrong(reason="photos_do_not_open"), "accepted": looks_wrong(approved=APPROVED),
                "recoverable": good(), "broken": broken(), "accepted_recoverable": good(approved=APPROVED)}
        urls = {name: _server(self, _folder(self, run), "owner") for name, run in runs.items()}
        urls |= {"none": _server(self, mode="owner"), "public": _server(self, _folder(self, looks_wrong())),
                 "public_accepted": _server(self, _folder(self, looks_wrong(approved=APPROVED)))}
        doms = _shown(urls)
        for name in ("looks_wrong", "planted", "photos"):         # a planted one too: the refusal says why
            self.assertEqual(doms[name].shown("accept"), PART, name)
        for name in ("accepted", "recoverable", "broken", "accepted_recoverable", "none"):
            self.assertEqual(doms[name].shown("accept"), "", name)
        for name in ("public", "public_accepted"):
            self.assertEqual([e for e in doms[name].all if e["attrs"].get("id") in ("accept", "reason")], [], name)
        for name in ("accepted", "public_accepted", "accepted_recoverable"):
            self.assertEqual(doms[name].shown("accepted"), ACCEPTED, name)
        for name in ("looks_wrong", "public", "none"):
            self.assertEqual(doms[name].shown("accepted"), "", name)
        for dom in doms.values():
            at = {e["attrs"].get("id"): i for i, e in enumerate(dom.all)}
            self.assertEqual(sorted(("headline", "accepted", "loss"), key=at.get), ["headline", "accepted", "loss"])
            Shown.assert_order(self, dom)
            if "accept" in at:
                self.assertLess(at["accept"], at["restore-button"])     # above Restore

    def test_pressing_it(self):
        release, asked = threading.Event(), []
        self.addCleanup(release.set)

        def approve(run_id, reason):
            asked.append((run_id, reason))
            if reason == "slow":
                release.wait(30)
            if reason == "planted":
                raise ledger.Refused(PLANTED_WORDS)
            if reason == "boom":
                raise RuntimeError("boom")
        base = _folder(self, looks_wrong())
        urls = {}
        for reason in ("ok", "slow", "planted", "boom", "", "<b>x</b>"):
            with mock.patch.object(settings, "BASE", base):
                real = web.handler("owner")

            class Handler(real):
                press = PRESS % json.dumps(reason)

                def do_GET(self):
                    if self.path == "/press":
                        return self._send(200, self.press, {"Content-Type": "text/html; charset=utf-8"})
                    with SERVING, mock.patch.object(settings, "BASE", base), \
                            mock.patch.object(settings, "now", return_value=NOW):
                        super().do_GET()

                def log_message(self, *args):
                    pass
            urls[reason] = f"http://127.0.0.1:{helpers.serve(self, Handler).server_port}/press"
        with mock.patch.object(ledger, "approve", approve), mock.patch("sys.stderr", new_callable=io.StringIO):
            doms = _shown(urls)
        said = {reason: json.loads(doms[reason].shown("said")) for reason in urls}
        checking, done = "Checking the backup in Box…", "Accepted. Later backups are compared with this one."
        self.assertEqual(said["slow"], [checking, checking])
        self.assertEqual(said["ok"][1], done)
        self.assertEqual(said["planted"][1], PLANTED_WORDS)
        self.assertEqual(said["boom"][1], "That did not work.")
        self.assertEqual(said[""], [TYPE_A_REASON, TYPE_A_REASON])              # refused at once
        self.assertEqual(said["<b>x</b>"][1], done)
        self.assertEqual(sorted(asked), sorted(("2027-01-01T050002Z", r) for r in ("ok", "slow", "planted", "boom",
                                                                                   "<b>x</b>")))

    # Settled after the review, points 1 and 2: the reason and the answer belong to one result.
    OLDER = "2027-01-01T040002Z"

    def owner(self, bases, expected=None, harness="", release=None):
        """The owner's page on bases[0]'s records, then on bases[-1]'s once /switch was asked for, and HARNESS at
        /harness. GET /api/expected gives EXPECTED if given; /release sets RELEASE."""
        at = [bases[0]]
        with mock.patch.object(settings, "BASE", bases[0]):
            real = web.handler("owner")

        class Handler(real):
            def do_GET(self):
                if self.path == "/harness":
                    return self._send(200, harness, {"Content-Type": "text/html; charset=utf-8"})
                if self.path in ("/switch", "/release"):
                    if self.path == "/switch":
                        at[0] = bases[-1]
                    else:
                        release.set()
                        time.sleep(0.2)                           # its answer is kept before the page asks again
                    return self._send(200, "", {"Content-Type": "text/plain"})
                if self.path == "/api/expected" and expected is not None:
                    return self._answer(200, expected)
                with SERVING, mock.patch.object(settings, "BASE", at[0]), \
                        mock.patch.object(settings, "now", return_value=NOW):
                    super().do_GET()

            def log_message(self, *args):
                pass
        return f"http://127.0.0.1:{helpers.serve(self, Handler).server_port}"

    def test_a_newer_result_empties_the_reason_and_the_answer(self):
        release, asked = threading.Event(), []
        self.addCleanup(release.set)

        def approve(run_id, reason):
            asked.append((run_id, reason))
            release.wait(30)
        older = looks_wrong(run_id=self.OLDER, started_at="2027-01-01T04:00:02Z", finished_at="2027-01-01T04:00:49Z")
        harness = """<!DOCTYPE html><html><body>
<iframe src="/" style="width:390px;height:900px;border:0"></iframe><p id="said"></p>
<script>
  // Presses for the older result and types another reason for it; then a newer result comes, and the older one's
  // answer. At the end it presses once more. Keeps the reason and what the part says each time.
  const said = [];
  onload = () => {
    const $ = (id) => document.querySelector("iframe").contentDocument.getElementById(id);
    const keep = () => said.push([$("reason").value, $("accept-said").textContent]);
    setTimeout(() => { $("reason").value = "slow"; $("accept-button").click(); }, 500);
    setTimeout(() => { keep(); $("reason").value = "typed for the older result"; fetch("/switch"); }, 1000);
    setTimeout(() => fetch("/release"), 5500);
    setTimeout(() => { keep(); $("accept-button").click(); }, 9500);
    setTimeout(() => { keep(); document.getElementById("said").textContent = JSON.stringify(said); }, 10500);
  };
</script></body></html>"""
        url = self.owner([_folder(self, older), _folder(self, older, looks_wrong())], harness=harness, release=release)
        with mock.patch.object(ledger, "approve", approve):
            dom = Dom(helpers.chrome(url + "/harness", budget=12000))
        self.assertEqual(json.loads(dom.shown("said")), [["slow", "Checking the backup in Box…"], ["", ""],
                                                         ["", TYPE_A_REASON]])
        self.assertEqual(asked, [(self.OLDER, "slow")])          # nothing was asked for the newer result

    def test_after_a_reload_only_the_answer_about_the_result_shown(self):
        newest = looks_wrong()["run_id"]
        answers = {"older_done": {"state": "done", "error": None, "run_id": self.OLDER},
                   "older_refused": {"state": "error", "error": PLANTED_WORDS, "run_id": self.OLDER},
                   "this_refused": {"state": "error", "error": PLANTED_WORDS, "run_id": newest}}
        base = _folder(self, looks_wrong())
        doms = _shown({name: self.owner([base], expected) for name, expected in answers.items()})
        self.assertEqual({name: dom.shown("accept-said") for name, dom in doms.items()},
                         {"older_done": "", "older_refused": "", "this_refused": PLANTED_WORDS})


# Slice 11: the page extras.
def _text(element):
    return Dom("").text(element)


def _kids(element):
    """The elements right inside ELEMENT, without its text."""
    return [k for k in element["kids"] if isinstance(k, dict)]


def _inside(element):
    """ELEMENT and every element in it."""
    yield element
    for k in _kids(element):
        yield from _inside(k)


def _steps(ul):
    """(text, width of its bar in %) of each step in the list UL. The bar is decoration: hidden from readers."""
    found = []
    for li in _kids(ul):
        [bar] = [e for e in _inside(li) if e["attrs"].get("aria-hidden") == "true"]
        assert _text(bar) == "", bar                                             # the words say everything
        styles = " ".join(e["attrs"].get("style") or "" for e in _inside(bar))
        [width] = re.findall(r"width:\s*([\d.]+)%", styles)
        found.append((_text(li), float(width)))
    return found


class Steps(unittest.TestCase):
    """Decision 2: each step's name, a bar as long as its share of the longest step, and its time."""

    def test_names_times_widths(self):
        plain = _state(_folder(self, good()))
        odd = [{"name": "download", "seconds": None}, {"name": "wipe", "seconds": "3"}, {"name": "restore"},
               {"name": "<b>photos</b>", "seconds": 1000000}, {"name": "checks", "seconds": -1},
               {"name": "checks", "seconds": 250000}]
        doms = _shown({"drawn": _server(self, state={**plain, "stages": [
                           {"name": "download", "seconds": 2}, {"name": "wipe", "seconds": 8.0},
                           {"name": "restore", "seconds": 0.0}, {"name": "photos", "seconds": 4.04}]}),
                       "zero": _server(self, state={**plain, "stages": [{"name": "download", "seconds": 0}]}),
                       "odd": _server(self, state={**plain, "stages": odd}),
                       "none": _server(self, state={**plain, "stages": []})})
        drawn = doms["drawn"]
        self.assertEqual(drawn.shown("stages-title"), "How long each step took")
        self.assertEqual(drawn.find("stages-title")["tag"], "h2")
        self.assertEqual([t for t, _ in _steps(drawn.find("stages"))], ["download 2.0 s", "wipe 8.0 s", "restore 0.0 s",
                                                                   "photos 4.0 s"])
        for (_, width), share in zip(_steps(drawn.find("stages")), (25, 100, 0, 50.5)):
            self.assertAlmostEqual(width, share, 1)
        at = {e["attrs"].get("id"): i for i, e in enumerate(drawn.all)}
        self.assertLess(at["photos"], at["stages-title"])                          # where the line stood
        self.assertEqual(at["stages-title"] + 1, at["stages"])
        self.assertLess(at["stages"], at["report"])
        self.assertEqual(_steps(doms["zero"].find("stages")), [("download 0.0 s", 0)])   # no number: no step
        self.assertEqual(_steps(doms["odd"].find("stages")), [("<b>photos</b> 1000000.0 s", 100), ("checks 250000.0 s", 25)])
        self.assertEqual([e for e in doms["odd"].all if e["tag"] == "b"], [])
        self.assertEqual((doms["none"].shown("stages-title"), doms["none"].shown("stages")), ("", ""))
        self.assertTrue(doms["none"].hidden(doms["none"].find("stages-title")))
        served = Dom(helpers.get(_server(self, _folder(self, good())) + "/")[1].decode())      # without JavaScript
        self.assertTrue(served.hidden(served.find("stages-title")))


PLAY = """<!DOCTYPE html><html><body>
<iframe src="/" style="width:%dpx;height:900px;border:0"></iframe>
<p id="snaps"></p>
<script>
  // What a visitor does, [milliseconds after the page loaded, "click" on the replay's summary, or "snap"]. A snap keeps
  // the replay and the steps as they are then, each bar in the replay (how full it is, and how it moves: headless
  // Chrome's own time hardly moves animations, so only the computed transition says it fills), the page's width and
  // headline, and how wide each bar's track is drawn in the steps and in the replay.
  const acts = %s, snaps = [];
  onload = () => {
    const page = document.querySelector("iframe").contentDocument;
    for (const [ms, what] of acts) setTimeout(() => {
      if (what === "click") return page.querySelector("#replay summary").click();
      const full = [...page.querySelectorAll("#replay [aria-hidden=true]")].map((bar) => [
        bar.firstElementChild.getBoundingClientRect().width / bar.getBoundingClientRect().width,
        getComputedStyle(bar.firstElementChild).transitionProperty,
        getComputedStyle(bar.firstElementChild).transitionDuration]);
      const tracks = (list) => [...page.querySelectorAll(list + " [aria-hidden=true]")].map(
        (bar) => bar.getBoundingClientRect().width);
      snaps.push([page.getElementById("replay").outerHTML, page.getElementById("stages").outerHTML, full,
                  page.documentElement.scrollWidth, page.getElementById("headline").textContent,
                  {stages: tracks("#stages"), replay: tracks("#replay")}]);
      if (snaps.length === acts.filter((a) => a[1] === "snap").length)
        document.getElementById("snaps").textContent = JSON.stringify(snaps);
    }, ms);
  };
</script></body></html>"""
RUN = [{"name": "download", "seconds": 0.4}, {"name": "wipe", "seconds": 1.2}, {"name": "restore", "seconds": 0.0},
       {"name": "photos", "seconds": 0.2}, {"name": "checks", "seconds": 0.2}]            # 2 s in all
INTRO = "A replay of the drill of 1 Jan 2027, 05:00 UTC, with the time each step really took. This replay runs nothing."
HALF = f"Play the latest drill {INTRO} download 0.4 s wipe"                             # 1 s into it
DONE = f"Play the latest drill {INTRO} download 0.4 s wipe 1.2 s restore 0.0 s photos 0.2 s checks 0.2 s Recoverable."


def _played(test, acts, *states, width=1000, flags=()):
    """({"replay", "steps", "full", "wide", "headline", "tracks"} at each snap of ACTS, in Chrome; the paths asked for).
    /api/state is STATES[0], then the next one at each next request; the last one stays."""
    base, paths = _folder(test), []

    class Handler(web.handler("public")):
        def do_GET(self):
            paths.append(self.path)
            if self.path == "/play":
                return self._send(200, PLAY % (width, json.dumps(acts)), {"Content-Type": "text/html; charset=utf-8"})
            if self.path == "/api/state":
                return self._answer(200, states[min(paths.count("/api/state"), len(states)) - 1])
            with SERVING, mock.patch.object(settings, "BASE", base), mock.patch.object(settings, "now", return_value=NOW):
                super().do_GET()

        def log_message(self, *args):
            pass
    url = f"http://127.0.0.1:{helpers.serve(test, Handler).server_port}/play"
    page = Dom(helpers.chrome(url, budget=acts[-1][0] + 1000, flags=flags))
    snaps = json.loads("".join(page.find("snaps")["kids"]))
    return [{"replay": Dom(replay).find("replay"), "steps": Dom(steps).find("stages"), "full": full, "wide": wide,
             "headline": headline, "tracks": tracks} for replay, steps, full, wide, headline, tracks in snaps], paths


class Replay(unittest.TestCase):
    """Decision 3: "Play the latest drill" replays the stored run with its real times, and starts nothing."""

    def state(self, **change):
        return {**_state(_folder(self, good())), "stages": RUN, **change}

    def test_closed_at_first(self):
        doms = _shown({"closed": _server(self, state=self.state()), "none": _server(self, state=self.state(stages=[])),
                       "unmeasured": _server(self, state=self.state(stages=[{"name": "wipe", "seconds": None}]))})
        dom = doms["closed"]
        replay = dom.find("replay")
        self.assertEqual(replay["tag"], "details")
        self.assertNotIn("open", replay["attrs"])
        self.assertEqual(dom.shown("replay"), "Play the latest drill")               # nothing else until it is opened
        self.assertEqual(_kids(replay)[0]["tag"], "summary")
        around = _kids(dom.find("stages")["parent"])
        self.assertIs(around[around.index(dom.find("stages")) + 1], replay)        # right under the steps
        for name in ("none", "unmeasured"):
            self.assertTrue(doms[name].hidden(doms[name].find("replay")), name)
        served = Dom(helpers.get(_server(self, _folder(self, good())) + "/")[1].decode())      # without JavaScript
        self.assertTrue(served.hidden(served.find("replay")))
        self.assertNotIn("open", served.find("replay")["attrs"])

    def test_opened(self):
        (half, done), _ = _played(self, [[500, "click"], [1500, "snap"], [3000, "snap"]], self.state())
        self.assertEqual(_text(half["replay"]), HALF)                                # the step that runs has no time yet
        self.assertEqual(half["full"][1][1:], ["width", "1.2s"])                     # its bar fills as it runs
        self.assertEqual(_text(done["replay"]), DONE)
        _, _, steps, last = _kids(done["replay"])                                    # after the summary and the words
        for (_, width), share in zip(_steps(steps), (33.3, 100, 0, 16.7, 16.7)):
            self.assertAlmostEqual(width, share, 0)
        self.assertEqual((_text(last), last["attrs"].get("class")), ("Recoverable.", "pass"))   # FIRST, in its colour

    def test_planted_and_no_time(self):
        state = {**_state(_folder(self, broken(planted="cut_off"))), "stages": RUN[:1], "finished_at": None}
        (done,), _ = _played(self, [[500, "click"], [1500, "snap"]], state)
        self.assertEqual(_text(done["replay"]), "Play the latest drill A replay of the drill, with the time each step "
                         "really took. This replay runs nothing. Planted by us for the demo. download 0.4 s Broken.")
        self.assertEqual(_kids(done["replay"])[-1]["attrs"].get("class"), "fail")

    def test_a_refresh_does_not_restart_or_change_it(self):
        later = self.state(stages=[{"name": "download", "seconds": 1.0}, {"name": "wipe", "seconds": 2.0}],
                           finished_at="2027-01-02T05:00:49Z", verdict="broken", headline="Broken. Something else.")
        acts = [[4000, "click"], [5500, "snap"], [6500, "snap"], [7000, "click"], [7100, "snap"], [7500, "click"],
                [7600, "snap"]]
        (mid, done, closed, again), paths = _played(self, acts, self.state(), later)
        self.assertEqual(_text(mid["steps"]), "download 1.0 s wipe 2.0 s")          # the refresh came meanwhile
        self.assertEqual(_text(mid["replay"]), HALF)                                 # and changed nothing in it
        self.assertEqual((_text(done["replay"]), done["headline"]), (DONE, "Broken. Something else."))
        self.assertEqual(_text(closed["replay"]), "Play the latest drill")           # closing it stops it
        self.assertEqual(_text(again["replay"]), "Play the latest drill A replay of the drill of 2 Jan 2027, 05:00 UTC, "
                         "with the time each step really took. This replay runs nothing. download")   # from the start
        self.assertEqual([p for p in paths if p not in ("/api/state", "/favicon.ico")], ["/play", "/"])   # Chrome's
        self.assertLessEqual(paths.count("/favicon.ico"), 1)                         # own, not the page's
        self.assertEqual(paths.count("/api/state"), 2)                               # at 0 and 5 s

    def test_closed_while_it_plays(self):
        """Review: closed midway, its timer stops; opened again, it plays once, from the start."""
        (done,), _ = _played(self, [[500, "click"], [1200, "click"], [1400, "click"], [4000, "snap"]], self.state())
        self.assertEqual(_text(done["replay"]), DONE)                                # the verdict once

    def test_every_track_is_equally_long(self):
        """Review: each row's bar has a track as long as every other's, whatever its time says and before it is there."""
        odd = [{"name": "download", "seconds": 0.0}, {"name": "wipe", "seconds": 1000000},
               {"name": "restore", "seconds": 12.5}, {"name": "photos", "seconds": 0.2}]
        for width in (1000, 320):
            with self.subTest(width=width):
                (still,), _ = _played(self, [[500, "snap"]], self.state(stages=odd), width=width)
                self.assertEqual(len(still["tracks"]["stages"]), 4)
                self.assertGreater(min(still["tracks"]["stages"]), 40)
                for track in still["tracks"]["stages"]:
                    self.assertAlmostEqual(track, still["tracks"]["stages"][0], delta=0.5)
                (half, done), _ = _played(self, [[500, "click"], [1500, "snap"], [3000, "snap"]], self.state(),
                                          width=width)
                self.assertEqual(_text(half["replay"]), HALF)                        # wipe runs, without its time yet
                self.assertLessEqual(done["wide"], width)
                tracks = still["tracks"]["stages"][:1] + half["tracks"]["replay"] + done["tracks"]["replay"]
                self.assertEqual(len(tracks), 1 + 2 + 5)
                for track in tracks:
                    self.assertAlmostEqual(track, tracks[0], delta=0.5)

    def test_a_refresh_without_steps_does_not_hide_it(self):
        """Review: while open it stays and plays on; once closed it follows the latest state again."""
        acts = [[4000, "click"], [5500, "snap"], [6500, "snap"], [7000, "click"], [7100, "snap"]]
        (mid, done, closed), _ = _played(self, acts, self.state(), self.state(stages=[]))
        self.assertEqual(_text(mid["steps"]), "")                                    # the refresh came meanwhile
        for snap in (mid, done):
            self.assertNotIn("hidden", snap["replay"]["attrs"])
        self.assertEqual(_text(mid["replay"]), HALF)
        self.assertEqual(_text(done["replay"]), DONE)
        self.assertIn("hidden", closed["replay"]["attrs"])                           # closed: no steps, so hidden

    def test_phone_focus_reduced_motion(self):
        (done,), _ = _played(self, [[500, "click"], [3000, "snap"]], self.state(planted=True), width=320)
        self.assertLessEqual(done["wide"], 320)                                      # no sideways scrolling
        self.assertIn("Planted by us for the demo.", _text(done["replay"]))
        (half,), _ = _played(self, [[500, "click"], [1500, "snap"]], self.state(),
                             flags=["--force-prefers-reduced-motion"])
        self.assertEqual(_text(half["replay"]), HALF)                                # the steps still come at their times
        self.assertEqual(half["full"][1][1], "none")                                 # but the bars don't move:
        self.assertAlmostEqual(half["full"][1][0], 1, 2)                             # full at once
        with open(web.PAGE) as f:
            page = f.read()
        style = re.search(r"<style>(.*?)</style>", page, re.S)[1]
        focus = re.search(r"([^{}]*:focus-visible[^{}]*)\{([^}]*)\}", style)
        self.assertRegex(focus[1], r"(^|[\s,])summary:focus-visible")
        self.assertIn("outline", focus[2])
        public = page.split("{{owner}}<script>")[0]
        public = re.sub(r"\{\{owner\}\}.*?\{\{/owner\}\}", "", public, flags=re.S).lower()
        for word in ("<form", "<button", "token"):                                   # still none on the public page
            self.assertNotIn(word, public)


def _chunks(png):
    """The type of each chunk of the PNG file PNG, in order."""
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    at, found = 8, []
    while at < len(png):
        length = int.from_bytes(png[at:at + 4], "big")
        found.append(png[at + 4:at + 8].decode("ascii"))
        at += 12 + length
    return found


class Picture(unittest.TestCase):
    """Decisions 5 to 7: web/preview.png, its route, and the lines in the head that name it."""

    def test_the_file(self):
        with open(web.PREVIEW, "rb") as f:
            png = f.read()
        self.assertEqual(png[12:16], b"IHDR")
        self.assertEqual((int.from_bytes(png[16:20], "big"), int.from_bytes(png[20:24], "big")), (1200, 630))
        self.assertLess(len(png), 300_000)
        chunks = _chunks(png)
        self.assertEqual((chunks[0], chunks[-1]), ("IHDR", "IEND"))
        self.assertEqual(set(chunks) & {"tEXt", "zTXt", "iTXt", "tIME", "eXIf"}, set())    # no words and no time

    def test_the_route(self):
        helpers.use(self, {"RD_BASE": helpers.workdir(self)})
        with open(web.PREVIEW, "rb") as f:
            png = f.read()
        for mode in ("public", "owner"):
            url = f"http://127.0.0.1:{helpers.serve(self, web.handler(mode)).server_port}/preview.png"
            with urllib.request.urlopen(url, timeout=5) as r:
                self.assertEqual((r.status, r.headers["Content-Type"], r.read()), (200, "image/png", png), mode)
            if mode == "public":
                for method in ("POST", "PUT", "DELETE", "HEAD", "PATCH", "BREW"):
                    self.assertEqual(helpers.request(method, url)[0], 405, method)

    def test_the_head(self):
        with open(web.PAGE) as f:
            head = f.read().split("</head>")[0]
        for line in ('<meta property="og:image" content="https://drill-agent-canvb.sprites.app/preview.png">',
                     '<meta property="og:image:width" content="1200">', '<meta property="og:image:height" content="630">',
                     '<meta name="twitter:card" content="summary_large_image">'):
            self.assertEqual(head.count(line), 1, line)
        self.assertRegex(head, r'<meta property="og:image:alt" content="Restore Drill[^"{}]{10,}">')
        self.assertNotIn("{{", head.split("{{owner}}")[0])                             # never from the Host header


class CheckThePicture(Ops):
    """Decision 8: ops/deploy.sh check also asks for /preview.png, signed out."""

    def test_it(self):
        self.assertEqual(self.ops("deploy.sh", "check"), 0, self.output)
        self.assertIn("/preview.png", self.output)
        for picture in ((404, "text/plain"), (500, "image/png"), (200, "text/html"), (200, "image/jpeg")):
            with self.subTest(picture):
                self.page(b"<html>Recoverable.</html>", picture=picture)
                self.assertEqual(self.ops("deploy.sh", "check"), 1)
                self.assertIn("FAILED  /preview.png", self.output)
