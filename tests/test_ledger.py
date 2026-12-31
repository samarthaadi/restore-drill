import datetime as dt
import json
import os
import unittest
from unittest import mock

from agent import ledger
from common import settings
from tests import helpers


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
