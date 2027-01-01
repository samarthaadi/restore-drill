import datetime as dt
import json
import os
import re
import subprocess
import sys
import threading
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
          "next_run_at", "overdue", "report_saved",
          "photos_found"}                       # the contract's list, and nothing else; photos_found from slice 4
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
                                           "31 Dec 02:00.")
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

    def page(self, body, status=200):
        self.tell("url", "Your sprite: " + helpers.Fixed(self, status, body).url + "\n")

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
