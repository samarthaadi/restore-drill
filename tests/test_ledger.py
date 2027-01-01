import datetime as dt
import io
import json
import os
import subprocess
import sys
import time
import unittest
from contextlib import redirect_stdout
from unittest import mock

from agent import ledger, verdict
from common import box, settings
from tests import helpers, test_web


class Ledger(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(settings, "BASE", helpers.workdir(self))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.runs = os.path.join(settings.BASE, "runs")

    def test_open_run(self):
        run = ledger.open_run("wipe_check")
        with open(os.path.join(self.runs, run["run_id"] + ".json")) as f:
            saved = json.load(f)
        self.assertEqual((saved["kind"], saved["state"]), ("wipe_check", "running"))
        self.assertEqual(saved, run)

    def test_bad_kind(self):
        with self.assertRaises(ValueError):
            ledger.open_run("banana")
        self.assertFalse(os.path.exists(self.runs) and os.listdir(self.runs))

    def test_same_second(self):
        frozen = settings.now().replace(microsecond=0)
        with mock.patch.object(settings, "now", return_value=frozen):
            first, second = ledger.open_run("wipe_check"), ledger.open_run("wipe_check")
        self.assertNotEqual(first["run_id"], second["run_id"])
        self.assertEqual(sorted(os.listdir(self.runs)), sorted([first["run_id"] + ".json", second["run_id"] + ".json"]))

    def test_latest_none(self):
        self.assertIsNone(ledger.latest(["wipe_check"]))

    def finished(self, kind, when):
        with mock.patch.object(settings, "now", return_value=when):
            run = ledger.open_run(kind)
        run["state"] = "done"
        ledger.save(run)
        return run

    def test_latest_newest_finished(self):
        start = settings.now().replace(microsecond=0)
        old = self.finished("wipe_check", start)
        new = self.finished("wipe_check", start + dt.timedelta(seconds=1))
        self.assertEqual(ledger.latest(["wipe_check"]), new)
        self.assertNotEqual(old, new)

    def test_latest_skips_running_and_other_kinds(self):
        start = settings.now().replace(microsecond=0)
        wanted = self.finished("wipe_check", start)
        self.finished("nightly", start + dt.timedelta(seconds=1))
        with mock.patch.object(settings, "now", return_value=start + dt.timedelta(seconds=2)):
            ledger.open_run("wipe_check")                                       # still running
        self.assertEqual(ledger.latest(["wipe_check"]), wanted)
        self.assertEqual(ledger.latest(["manual"]), None)

    def test_latest_tenth_run_in_one_second(self):
        start = settings.now().replace(microsecond=0)
        runs = [self.finished("wipe_check", start) for _ in range(10)]
        self.assertEqual(ledger.latest(["wipe_check"])["run_id"], runs[-1]["run_id"])

    def test_damaged_record_is_skipped(self):
        start = settings.now().replace(microsecond=0)
        good = self.finished("wipe_check", start)
        damaged = self.finished("wipe_check", start + dt.timedelta(seconds=1))
        with open(os.path.join(self.runs, damaged["run_id"] + ".json"), "w") as f:
            f.write('{"kind": "wipe_check", "state": "do')                           # half written
        self.assertEqual(ledger.latest(["wipe_check"]), good)

    def test_record_that_is_not_an_object_is_skipped(self):
        good = self.finished("wipe_check", settings.now().replace(microsecond=0))
        with open(os.path.join(self.runs, "2999-01-01T000000Z.json"), "w") as f:
            f.write('["wipe_check"]')
        self.assertEqual(ledger.latest(["wipe_check"]), good)

    def test_odd_entries_are_skipped(self):
        good = self.finished("wipe_check", settings.now().replace(microsecond=0))
        unreadable = os.path.join(self.runs, "2999-01-01T000000Z.json")
        with open(unreadable, "w") as f:
            f.write("{}")
        os.chmod(unreadable, 0)
        self.addCleanup(os.chmod, unreadable, 0o600)
        os.mkdir(os.path.join(self.runs, "2999-01-01T000001Z.json"))
        with open(os.path.join(self.runs, "2999-01-01T000002Z-copy.json"), "w") as f:
            f.write(json.dumps(dict(good, run_id="copy")))
        self.assertEqual(ledger.latest(["wipe_check"]), good)


HOLD = """
import sys, time
from agent import ledger
with ledger.lock():
    run = ledger.open_run("nightly")
    print(run["run_id"], flush=True)
    time.sleep(60)
"""


class Lock(unittest.TestCase):
    """One drill at a time, with a lock the system releases when its holder dies."""

    def setUp(self):
        helpers.use(self, {"RD_BASE": helpers.workdir(self)})

    def holder(self):
        """Another process that holds the lock and has a running record. Gives (process, its run ID)."""
        env = {k: v for k, v in os.environ.items() if not k.startswith("RD_")} | {"RD_BASE": settings.BASE}
        proc = subprocess.Popen([sys.executable, "-c", HOLD], cwd=helpers.ROOT, env=env, stdout=subprocess.PIPE,
                                text=True)
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        return proc, proc.stdout.readline().strip()

    def record(self, run_id):
        with open(os.path.join(settings.BASE, "runs", run_id + ".json")) as f:
            return json.load(f)

    def test_one_at_a_time(self):
        self.holder()
        with self.assertRaises(ledger.Locked) as caught:
            with ledger.lock():
                self.fail("got the lock while another drill holds it")
        self.assertIn("another drill is running", str(caught.exception))

    def test_twice_in_one_process(self):
        with ledger.lock():
            with self.assertRaises(ledger.Locked):
                with ledger.lock():
                    pass
        with ledger.lock():                      # free again afterwards
            pass

    def test_a_killed_holder_lets_go_at_once(self):
        proc, _ = self.holder()
        proc.kill()
        proc.wait()
        began = time.monotonic()
        with ledger.lock():
            pass
        self.assertLess(time.monotonic() - began, 1)

    def test_released_after_a_crash(self):
        with self.assertRaises(RuntimeError):
            with ledger.lock():
                raise RuntimeError("boom")
        with ledger.lock():
            pass

    def test_a_killed_run_becomes_interrupted(self):
        proc, run_id = self.holder()
        proc.kill()
        proc.wait()
        with ledger.lock():
            ledger.mark_interrupted()
        run = self.record(run_id)
        self.assertEqual((run["state"], run["verdict"], run["reason"]), ("done", "not_tested", "interrupted"))
        self.assertEqual(run["headline"], "Not tested. The drill stopped before it finished.")
        self.assertEqual(ledger.latest(["nightly"])["run_id"], run_id)

    def test_the_live_run_is_left_alone(self):
        _, run_id = self.holder()
        with self.assertRaises(RuntimeError):            # only the lock's holder may mark
            ledger.mark_interrupted()
        with self.assertRaises(ledger.Locked):
            with ledger.lock():
                ledger.mark_interrupted()
        self.assertEqual(self.record(run_id)["state"], "running")

    def test_marking_leaves_other_records_alone(self):
        runs = os.path.join(settings.BASE, "runs")
        os.makedirs(runs)
        done = {"format": 1, "run_id": "2027-01-01T050002Z", "kind": "nightly", "state": "done",
                "verdict": "recoverable", "reason": "ok"}
        odd = {"2027-01-01T050003Z.json": "[1, 2]", "2027-01-01T050004Z.json": '{"state": "runn',
               "2027-01-01T050005Z.json": '{"state": "running", "run_id": "../../elsewhere"}',
               "notes.json": '{"state": "running"}'}
        settings.write_json(os.path.join(runs, "2027-01-01T050002Z.json"), done)
        for name, text in odd.items():
            with open(os.path.join(runs, name), "w") as f:
                f.write(text)
        with ledger.lock():
            ledger.mark_interrupted()
        self.assertEqual(self.record("2027-01-01T050002Z"), done)
        for name in ("2027-01-01T050003Z.json", "2027-01-01T050004Z.json", "notes.json"):
            with open(os.path.join(runs, name)) as f:
                self.assertEqual(f.read(), odd[name])
        self.assertEqual(self.record("2027-01-01T050005Z")["reason"], "interrupted")     # written in its own file
        self.assertEqual(sorted(os.listdir(runs)), sorted(list(odd) + ["2027-01-01T050002Z.json"]))


class Report(unittest.TestCase):
    """The report in Box: fixed words and measured numbers, one file per run, never replaced."""

    def setUp(self):
        self.box = helpers.SmallBox(self)
        helpers.use(self, {"RD_BASE": helpers.workdir(self), "RD_BOX_PATIENCE_S": "1", "RD_BOX_FIRST_WAIT_S": "0.01",
                           "RD_BOX_LONGEST_WAIT_S": "0.05"})

    def reports(self):
        folder = self.box.folder_named("restore-drill", "reports")
        return {f["name"]: f["data"].decode() for f in self.box.files.values() if folder and f["parent"] == folder}

    def test_the_text(self):
        text = ledger.markdown(test_web.record())
        for words in ("**Recoverable. Photos not opened.**", "- Verdict: recoverable (ok)", "- Kind: manual",
                      "- Started: 2027-01-01T05:00:02Z", "- Finished: 2027-01-01T05:00:49Z",
                      "- Backup tried: 2027-01-01T020003Z", "- Last good backup: taken 2027-01-01T02:00:03Z",
                      "- Loss at drill time: at most 4 hours", "- Getting the data back: 1.6 s",
                      "- Notes: 240 of 240 came back", "- The database restores: pass", "- Row counts match: pass",
                      "- Photos open in the app: not_checked", "- download 0.5 s", "- wipe 3.1 s"):
            self.assertIn(words, text)
        self.assertNotIn("Planted", text)

    def test_the_time_of_an_older_backup_is_not_tonights(self):
        text = ledger.markdown(test_web.record(verdict="broken", reason="restore_failed"))
        self.assertIn("- Getting the older backup back: 1.6 s", text)
        self.assertNotIn("Getting the data back", text)

    def test_findings(self):
        run = test_web.record(verdict="looks_wrong", reason="looks_wrong",
                              findings=["There are no notes.", "heliotrope-ledger"])
        text = ledger.markdown(run)
        self.assertIn("\n- There are no notes.\n", text)
        self.assertNotIn("heliotrope", text)
        self.assertNotIn("Findings", ledger.markdown(test_web.record()))

    def test_nothing_private(self):
        text = ledger.markdown(test_web.leaky())
        for secret in test_web.SECRETS + ("no_wipe", "v7", "label for"):
            self.assertNotIn(secret, text)
        self.assertIn("Planted by us for the demo.", text)

    def test_the_loss_is_at_drill_time(self):
        run = test_web.record()
        with mock.patch.object(settings, "now", return_value=settings.now() + dt.timedelta(days=3)):
            self.assertEqual(ledger.markdown(run), ledger.markdown(json.loads(json.dumps(run))))
        self.assertIn("- Loss at drill time: at most 4 hours", ledger.markdown(run))
        soon = test_web.record(last_proven={"backup_id": "2027-01-01T043000Z", "taken_at": "2027-01-01T04:30:00Z"})
        self.assertIn("- Loss at drill time: less than an hour", ledger.markdown(soon))

    def test_no_last_proven(self):
        for proven, words in ((None, "No backup has been proven yet."),
                              ({"unreadable": True}, "The record of the last good backup could not be read.")):
            text = ledger.markdown(test_web.record(verdict="not_tested", reason="box_unavailable", last_proven=proven))
            self.assertIn("**Not tested. Box could not be reached.**", text)
            self.assertIn(f"- Last good backup: {words}", text)
            self.assertNotIn("Loss at drill time", text)

    def test_odd_records(self):
        for change in ({"attempts": "x"}, {"attempts": [None]}, {"last_proven": "x"}, {"finished_at": None},
                       {"finished_at": "soon"}, {"recover_seconds": float("nan")}, {"verdict": "great"},
                       {"backup_id": "../../x"}, {"kind": "<script>"}, {"planted": "<b>"}, {"started_at": 5}):
            with self.subTest(change):
                text = ledger.markdown(test_web.record(**change))
                for odd in ("../../x", "<script>", "<b>", "nan"):
                    self.assertNotIn(odd, text)

    def test_saved_once(self):
        run = test_web.record()
        self.assertTrue(ledger.save_report(run))
        self.assertTrue(ledger.save_report(json.loads(json.dumps(run))))      # the same file: no second one
        self.assertEqual(self.reports(), {"2027-01-01T050002Z.md": ledger.markdown(run)})

    def test_the_answer_is_lost(self):
        self.box.lose_reply = 1
        self.assertTrue(ledger.save_report(test_web.record()))
        self.assertEqual(list(self.reports()), ["2027-01-01T050002Z.md"])

    def test_box_down(self):
        self.box.outage = lambda: 500
        with redirect_stdout(io.StringIO()):
            self.assertFalse(ledger.save_report(test_web.record()))

    def test_box_refuses(self):
        self.box.outage = lambda: 403
        with redirect_stdout(io.StringIO()):
            self.assertFalse(ledger.save_report(test_web.record()))

    def test_an_impossible_time(self):
        text = ledger.markdown(test_web.record(finished_at="2027-13-45T99:00:00Z", started_at="2027-02-30T05:00:00Z"))
        self.assertNotIn("2027-13", text)
        self.assertNotIn("Loss at drill time", text)

    def test_a_missing_report_is_named_after_its_file(self):
        ledger.save(test_web.record(run_id="2027-01-01T050002Z", report_saved=False))
        path = os.path.join(settings.BASE, "runs", "2027-01-01T050002Z.json")
        with open(path) as f:
            run = json.load(f)
        settings.write_json(path, {**run, "run_id": "2027-01-09T050002Z"})       # says another ID inside
        with redirect_stdout(io.StringIO()):
            ledger.save_missing_reports()
        self.assertEqual(list(self.reports()), ["2027-01-01T050002Z.md"])

    def test_one_report_in_conflict_does_not_block_the_others(self):
        made = self.records()
        reports = box.folder("reports", box.folder(settings.BOX_ROOT, "0"))
        self.box.add_file("2027-01-01T050002Z.md", reports, b"other contents")        # the oldest, for good
        with redirect_stdout(io.StringIO()) as out:
            ledger.save_missing_reports()
        self.assertIn("2027-01-01T050002Z", out.getvalue())
        self.assertEqual(self.reports()["2027-01-01T050002Z.md"], "other contents")      # never replaced
        self.assertIn("2027-01-06T050002Z.md", self.reports())
        saved = {name[:-5]: run.get("report_saved") for name, run in ledger._records()}
        self.assertEqual((saved["2027-01-01T050002Z"], saved["2027-01-06T050002Z"]), (False, True))
        self.assertTrue(made)

    def test_box_refusing_stops_the_missing_reports(self):
        self.records()
        self.box.outage = lambda: 403
        with redirect_stdout(io.StringIO()):
            ledger.save_missing_reports()
        uploads = [p for m, p, _, _ in self.box.requests if m == "POST"]
        self.assertEqual(len(uploads), 1)                              # one try, then it stops

    def test_a_later_unfinished_upload(self):
        run = test_web.record(later_unfinished=["2027-01-01T040003Z", "../x", 5])
        text = ledger.markdown(run)
        self.assertIn("- A later upload did not finish: 2027-01-01T040003Z", text)
        self.assertNotIn("../x", text)
        self.assertNotIn("did not finish", ledger.markdown(test_web.record()))
        self.assertNotIn("2027-01-01T040003Z", json.dumps(test_web.web.public_view(run, test_web.NOW)))

    def test_an_odd_run_id_is_not_sent(self):
        for run_id in ("../x", "2027-01-01T050002Z/../y", None, 5):
            with redirect_stdout(io.StringIO()):
                self.assertFalse(ledger.save_report(test_web.record(run_id=run_id)))
        self.assertEqual(self.box.requests, [])

    def records(self):
        runs = os.path.join(settings.BASE, "runs")
        os.makedirs(runs, exist_ok=True)
        made = {"2027-01-01T050002Z": dict(report_saved=False), "2027-01-02T050002Z": dict(report_saved=True),
                "2027-01-03T050002Z": dict(report_saved=None, planted="box_down", kind="rehearsal"),
                "2027-01-04T050002Z": dict(report_saved=False, state="running"),
                "2027-01-05T050002Z": dict(kind="wipe_check"), "2027-01-06T050002Z": dict(report_saved=False)}
        for run_id, change in made.items():
            ledger.save(test_web.record(run_id=run_id, **change))
        return made

    def test_missing_reports_are_saved_later(self):
        self.records()
        with redirect_stdout(io.StringIO()):
            ledger.save_missing_reports()
        self.assertEqual(sorted(self.reports()), ["2027-01-01T050002Z.md", "2027-01-06T050002Z.md"])
        saved = {name[:-5]: run.get("report_saved") for name, run in ledger._records()}
        self.assertEqual(saved, {"2027-01-01T050002Z": True, "2027-01-02T050002Z": True, "2027-01-03T050002Z": None,
                                 "2027-01-04T050002Z": False, "2027-01-05T050002Z": None, "2027-01-06T050002Z": True})

    def test_missing_reports_stop_at_the_first_failure(self):
        self.records()
        clock = helpers.FakeTime()
        self.box.outage = lambda: 500
        with mock.patch.object(ledger.box, "time", clock), redirect_stdout(io.StringIO()):
            ledger.save_missing_reports()
        self.assertLessEqual(clock.now, settings.BOX_PATIENCE_S)        # one wait for Box, not one per report
        self.assertEqual(self.reports(), {})


def utc(text):
    return dt.datetime.fromisoformat(text).replace(tzinfo=dt.timezone.utc)


class Nights(unittest.TestCase):
    """What the page says about the schedule: the nights, the next run, and whether it is overdue."""

    def setUp(self):
        helpers.use(self, {"RD_BASE": helpers.workdir(self)})
        self.config(timezone="UTC")

    def config(self, **values):
        settings.write_json(settings.config_path(), {"backup_at": "02:00", "drill_at": "05:00", **values})

    def add(self, kind, started, verdict_="recoverable", state="done", **change):
        ledger.save({"format": 1, "run_id": started.replace(":", "")[:17] + "Z", "kind": kind,
                     "state": state, "started_at": started + "Z", "verdict": verdict_, **change})

    def test_the_nights(self):
        self.add("nightly", "2027-01-01T05:00:02", "not_tested")
        self.add("second_chance", "2027-01-01T06:07:01", "recoverable")     # replaces that night's Not tested
        self.add("nightly", "2027-01-02T05:00:02", "broken")
        self.add("nightly", "2027-01-03T05:00:02", "not_tested")
        self.add("second_chance", "2027-01-03T06:07:01", "not_tested")
        for kind in ("manual", "rehearsal", "gate", "wipe_check"):          # never nights
            self.add(kind, f"2027-01-04T05:0{ledger.KINDS.index(kind)}:00", "recoverable")
        self.add("nightly", "2027-01-05T05:00:02", None, state="running")
        self.assertEqual(ledger.nights(), [
            {"time": "2027-01-03T06:07:01Z", "verdict": "not_tested", "kind": "second_chance"},
            {"time": "2027-01-02T05:00:02Z", "verdict": "broken", "kind": "nightly"},
            {"time": "2027-01-01T06:07:01Z", "verdict": "recoverable", "kind": "second_chance"}])

    def test_a_verdict_is_not_replaced_by_a_later_not_tested(self):
        self.add("nightly", "2027-01-01T05:00:02", "no_backup")
        self.add("second_chance", "2027-01-01T06:07:01", "not_tested")
        self.assertEqual([n["verdict"] for n in ledger.nights()], ["no_backup"])

    def test_only_runs_started_near_drill_at(self):
        # Slice 7: a scheduled kind started by hand (31 December, 21:40) is not a night
        self.add("nightly", "2026-12-31T21:40:00", "recoverable")
        self.add("nightly", "2027-01-01T04:59:59", "recoverable")           # one second before drill_at
        self.add("nightly", "2027-01-02T05:00:00", "broken")                # exactly drill_at
        self.add("second_chance", "2027-01-03T07:59:59", "looks_wrong")     # 2 h 59 min 59 s later
        self.add("nightly", "2027-01-04T08:00:00", "recoverable")           # 3 h later
        self.assertEqual([(n["time"], n["verdict"]) for n in ledger.nights()],
                         [("2027-01-03T07:59:59Z", "looks_wrong"), ("2027-01-02T05:00:00Z", "broken")])

    def test_near_drill_at_in_another_zone(self):
        self.config(timezone="Pacific/Auckland")                 # 05:00 there is 16:00 UTC in January
        self.add("nightly", "2027-01-01T15:59:59", "recoverable")
        self.add("nightly", "2027-01-02T16:00:00", "broken")
        self.add("nightly", "2027-01-03T18:59:59", "looks_wrong")
        self.add("nightly", "2027-01-04T19:00:00", "recoverable")
        self.add("nightly", "2027-01-05T05:00:00", "recoverable")           # 05:00 UTC, 18:00 there
        self.assertEqual([(n["time"], n["verdict"]) for n in ledger.nights()],
                         [("2027-01-03T18:59:59Z", "looks_wrong"), ("2027-01-02T16:00:00Z", "broken")])

    def test_a_run_started_by_hand_does_not_replace_a_not_tested(self):
        self.add("nightly", "2027-01-01T05:00:02", "not_tested")
        self.add("nightly", "2027-01-01T21:40:00", "recoverable")           # the same night, from 02:00 to 02:00
        self.assertEqual(ledger.nights(), [{"time": "2027-01-01T05:00:02Z", "verdict": "not_tested", "kind": "nightly"}])
        self.assertFalse(ledger.overdue(utc("2027-01-02T07:00:03")))        # overdue still counts it, as before
        self.assertTrue(ledger.overdue(utc("2027-01-02T23:40:00")))

    def test_nights_in_another_zone(self):
        self.config(timezone="Pacific/Auckland")                 # one night there spans two dates in UTC
        self.add("nightly", "2027-01-01T16:00:02", "not_tested")             # 05:00 on 2 January there
        self.add("second_chance", "2027-01-01T17:07:01", "recoverable")
        self.add("nightly", "2027-01-02T16:00:02", "broken")
        self.assertEqual([(n["time"], n["verdict"]) for n in ledger.nights()],
                         [("2027-01-02T16:00:02Z", "broken"), ("2027-01-01T17:07:01Z", "recoverable")])

    def test_odd_records_in_the_list(self):
        self.add("nightly", "2027-01-01T05:00:02", "recoverable")
        runs = os.path.join(settings.BASE, "runs")
        for name, text in (("2027-01-02T050002Z.json", '{"kind": "nightly", "state": "done", "started_at": "yesterday"}'),
                           ("2027-01-03T050002Z.json", "[1]"), ("2027-01-04T050002Z.json", '{"kind": "nigh'),
                           ("2027-01-05T050002Z.json", '{"kind": "nightly", "state": "done", "started_at": 5}'),
                           ("2027-01-05T060002Z.json", '{"kind": "nightly", "state": "done", '
                                                       '"started_at": "2027-13-45T99:00:00Z"}'),
                           ("2027-01-06T050002Z.json", '{"kind": "nightly", "state": "done", '
                                                       '"started_at": "2027-01-06T05:00:02Z", "verdict": "<b>great</b>"}')):
            with open(os.path.join(runs, name), "w") as f:
                f.write(text)
        self.assertEqual(ledger.nights(), [{"time": "2027-01-06T05:00:02Z", "verdict": None, "kind": "nightly"},
                                           {"time": "2027-01-01T05:00:02Z", "verdict": "recoverable", "kind": "nightly"}])

    def test_at_most_30_nights(self):
        for day in range(40):
            self.add("nightly", (utc("2027-01-01T05:00:02") + dt.timedelta(days=day)).isoformat()[:19])
        nights = ledger.nights()
        self.assertEqual((len(nights), nights[0]["time"]), (30, "2027-02-09T05:00:02Z"))

    def test_overdue(self):
        self.assertFalse(ledger.overdue(utc("2027-01-03T05:00:00")))       # before the first scheduled night
        self.add("manual", "2027-01-01T05:00:02")
        self.assertFalse(ledger.overdue(utc("2027-01-03T05:00:00")))
        self.add("nightly", "2027-01-01T05:00:02", "not_tested")
        self.assertFalse(ledger.overdue(utc("2027-01-02T06:00:02")))       # 25 hours
        self.assertTrue(ledger.overdue(utc("2027-01-02T07:00:02")))        # 26 hours
        self.add("second_chance", "2027-01-01T06:07:01")
        self.assertFalse(ledger.overdue(utc("2027-01-02T07:00:02")))

    def test_overdue_ignores_odd_and_running_records(self):
        self.add("nightly", "2027-01-01T05:00:02")
        self.add("nightly", "2027-01-02T05:00:02", None, state="running")   # stuck: it doesn't count
        with open(os.path.join(settings.BASE, "runs", "2027-01-02T060000Z.json"), "w") as f:
            f.write('{"kind": "nightly", "state": "done", "started_at": "soon"}')
        self.assertTrue(ledger.overdue(utc("2027-01-02T07:00:02")))

    def next_run(self, now, done=False):
        return ledger.iso(verdict.next_run(utc(now), done))

    def test_next_run(self):
        self.assertEqual(self.next_run("2027-01-02T04:59:00"), "2027-01-02T05:00:00Z")
        self.assertEqual(self.next_run("2027-01-02T05:00:00"), "2027-01-02T06:07:00Z")
        self.assertEqual(self.next_run("2027-01-02T05:01:00"), "2027-01-02T06:07:00Z")
        self.assertEqual(self.next_run("2027-01-02T05:01:00", done=True), "2027-01-03T05:00:00Z")
        self.assertEqual(self.next_run("2027-01-02T06:07:00"), "2027-01-03T05:00:00Z")
        self.assertEqual(self.next_run("2027-01-02T23:59:59"), "2027-01-03T05:00:00Z")

    def test_next_run_with_summer_time(self):
        self.config(timezone="Europe/London")
        self.assertEqual(self.next_run("2027-07-01T03:59:00"), "2027-07-01T04:00:00Z")        # 04:59 there
        self.assertEqual(self.next_run("2027-07-01T04:01:00"), "2027-07-01T05:07:00Z")
        self.assertEqual(self.next_run("2027-03-27T05:01:00", done=True), "2027-03-28T04:00:00Z")   # clocks go on
        self.assertEqual(self.next_run("2027-10-30T05:01:00", done=True), "2027-10-31T05:00:00Z")   # and back

    def test_next_run_in_another_zone(self):
        self.config(timezone="Pacific/Auckland", drill_at="05:30")
        self.assertEqual(self.next_run("2027-01-01T16:29:00"), "2027-01-01T16:30:00Z")
        self.assertEqual(self.next_run("2027-01-01T16:31:00"), "2027-01-01T17:07:00Z")
        self.assertEqual(self.next_run("2027-01-01T16:31:00", done=True), "2027-01-02T16:30:00Z")

    def test_done_tonight(self):
        self.add("nightly", "2027-01-02T05:00:02", "not_tested")
        self.assertFalse(ledger.done_tonight(utc("2027-01-02T05:30:00")))
        self.add("second_chance", "2027-01-02T06:07:02", "looks_wrong")
        self.assertTrue(ledger.done_tonight(utc("2027-01-02T06:30:00")))
        self.assertFalse(ledger.done_tonight(utc("2027-01-03T02:00:00")))     # a new night has begun
        self.assertTrue(ledger.done_tonight(utc("2027-01-03T01:59:59")))
