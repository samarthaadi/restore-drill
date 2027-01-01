import datetime as dt
import hashlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from agent import ledger, night, web
from app import backup
from common import memos, settings
from ops import demo
from tests import helpers


class Night(unittest.TestCase):
    """A real backup of the seeded Memos in the small Box, and the local bench with the real Postgres."""

    def setUp(self):
        self.box = helpers.SmallBox(self)
        self.bench = helpers.LocalBench(self)
        db, data = helpers.memos_db(self)
        base = os.path.join(helpers.workdir(self), "rd-data")
        helpers.use(self, {"RD_BASE": base, "RD_MEMOS_DATA": data, "RD_MEMOS": os.environ["RD_TEST_MEMOS"],
                           "RD_BENCH_URL": self.bench.url, "RD_POLL_S": "0.05", "RD_WIPE_PATIENCE_S": "20",
                           "RD_BOX_PATIENCE_S": "1", "RD_BOX_FIRST_WAIT_S": "0.01", "RD_BOX_LONGEST_WAIT_S": "0.05"})
        patcher = mock.patch.object(settings, "SPRITE_ENV", helpers.sprite_env(self.bench.dir))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.work = helpers.workdir(self)
        self.manifest = backup.make(self.work, db)
        helpers.sql(f"DROP DATABASE {db} WITH (FORCE)")           # the live app isn't on the bench
        taken = settings.unstamp(self.manifest["backup_id"])
        self.now = taken + dt.timedelta(hours=3)                   # the backup is due at its own minute
        settings.write_json(settings.config_path(), {"clean_checkpoint": "v1", "timezone": "UTC",
                                                     "backup_at": taken.strftime("%H:%M")})
        self.clock = helpers.FakeTime()

    def send(self, change_dump=None):
        if change_dump:
            change_dump(os.path.join(self.work, "memos.dump"))
        backup.send(self.work, self.manifest)

    def drill(self, *argv, kind="manual"):
        """One drill. Waits for Box and for a late backup go by on self.clock, not in real time."""
        with mock.patch.object(settings, "now", return_value=self.now), redirect_stdout(io.StringIO()) as out, \
                mock.patch.object(night, "time", self.clock), mock.patch.object(night.box, "time", self.clock):
            code = night.main(["--kind", kind, *argv])
        self.lines = out.getvalue().splitlines()
        return code

    def sent_recipes(self):
        """Wraps bench_client.attempt; the list fills with the recipe of each attempt."""
        real, sent = night.bench_client.attempt, []

        def attempt(*args, **kwargs):
            sent.append(kwargs.get("recipe", args[0] if args else None))
            return real(*args, **kwargs)
        patcher = mock.patch.object(night.bench_client, "attempt", attempt)
        patcher.start()
        self.addCleanup(patcher.stop)
        return sent

    def taken_words(self):
        """When this test's backup was taken, as the headline says it: 1 Jan, 02:00 UTC."""
        at = settings.unstamp(self.manifest["backup_id"])
        return f"{at.day} {at:%b}, {at:%H:%M} UTC"

    def runs(self):
        folder = os.path.join(settings.BASE, "runs")
        runs = []
        for name in sorted(os.listdir(folder), key=settings.record_order):      # oldest first, as the ledger counts
            with open(os.path.join(folder, name)) as f:
                runs.append(json.load(f))
        return runs


class Drill(Night):
    def test_whole_drill(self):
        self.send()
        self.assertEqual(self.drill(), 0, self.lines)
        [run] = self.runs()
        self.assertEqual((run["kind"], run["state"], run["verdict"], run["reason"]),
                         ("manual", "done", "recoverable", "ok"), self.lines)
        self.assertEqual(run["headline"], "Recoverable. Photos not opened.")
        self.assertEqual(run["backup_id"], self.manifest["backup_id"])
        self.assertEqual(run["last_proven"], {"backup_id": self.manifest["backup_id"],
                                              "taken_at": self.manifest["taken_at"], "tried_tonight": True})
        [attempt] = run["attempts"]
        self.assertEqual(attempt["isolation"], {"internet": "blocked", "connections": 0})
        self.assertTrue(attempt["wipe"]["new_instance"] and attempt["wipe"]["marker_gone"])
        self.assertEqual([c["id"] for c in attempt["checks"]],
                         ["arrived", "same_file", "restores", "counts", "app_opens", "photo_files", "photos_open",
                          "looks_like_last_proven"])
        self.assertEqual(attempt["facts"]["restored"]["notes"], 12)
        [app] = [c for c in attempt["checks"] if c["id"] == "app_opens"]           # slice 8: on the bench itself
        self.assertEqual((app["status"], app["expected"], app["actual"]), ("pass", 13, 13))    # 12 notes, 1 comment
        self.assertIsInstance(run["recover_seconds"], (int, float))
        self.assertEqual(self.bench.restores, 2)                  # once at the start of the test, once by the drill
        self.assertIn("verdict   recoverable", "\n".join(self.lines))
        self.assertNotIn(helpers.SECRET_WORD, json.dumps(run))
        view = json.dumps(web.public_view(run, self.now))         # what the page would show
        for private in (helpers.SECRET_WORD, "restored-", "owner", attempt["backup_id"], self.bench.url):
            self.assertNotIn(private, view)
        self.assertIn('"notes_restored": 12', view)

    def test_twice_in_a_row(self):
        self.send()
        self.assertEqual(self.drill(), 0, self.lines)
        self.assertEqual(self.drill(), 0, self.lines)
        self.assertEqual([r["verdict"] for r in self.runs()], ["recoverable", "recoverable"])
        self.assertEqual(self.bench.restores, 3)                  # each drill on a freshly wiped bench


class Damaged(Night):
    def assert_stops_before_the_bench(self, verdict_, reason):
        self.drill()
        [run] = self.runs()
        self.assertEqual((run["verdict"], run["reason"]), (verdict_, reason), self.lines)
        self.assertEqual(run["attempts"], [])
        self.assertEqual(self.bench.restores, 1)                  # only the test's own start: no wipe
        self.assertEqual(self.bench.files(), [])                  # nothing sent
        return run

    def change_one_byte(self, path):
        with open(path, "r+b") as f:
            f.seek(100)
            byte = f.read(1)
            f.seek(100)
            f.write(bytes([byte[0] ^ 1]))

    def test_damaged_after_hashing(self):
        self.send(self.change_one_byte)                          # Box's SHA-1 is of the damaged file
        run = self.assert_stops_before_the_bench("broken", "checksum_differs")
        self.assertEqual(run["headline"], "Broken. The backup changed after it was made. There is no older backup.")

    def test_manifest_damaged(self):
        backup.send(self.work, self.manifest)
        [m] = [i for i, f in self.box.files.items() if f["name"] == "manifest.json"]
        self.box.files[m]["data"] = b'{"format": 1, "taken'
        self.box.files[m]["sha1"] = hashlib.sha1(self.box.files[m]["data"]).hexdigest()
        self.assert_stops_before_the_bench("broken", "backup_incomplete")

    def test_manifest_names_another_file(self):
        self.manifest["dump"]["name"] = "../../.ssh/authorized_keys"
        self.send()
        self.assert_stops_before_the_bench("broken", "backup_incomplete")
        self.assertFalse(os.path.exists(os.path.join(settings.BASE, "..", ".ssh")))

    def test_manifest_of_odd_shapes(self):
        for change in ({"format": 2}, {"taken_at": "yesterday"}, {"tables": []}, {"facts": None},
                       {"dump": {"name": "memos.dump", "bytes": "12", "sha256": "x"}},
                       {"backup_id": "2020-01-01T000000Z"}, {"taken_at": "2027-01-01T02:0003Z"}):
            with self.subTest(change):
                self.assertFalse(night.readable({**self.manifest, **change}, self.manifest["backup_id"]))
        for tables in ({}, {"memo": 5}, {"memo": None}, {"memo": {}}, {"memo": {"rows": True}},
                       {"memo": {"rows": -1}}, {"memo": {"rows": "3"}}, {"memo": {"rows": 2.0}},
                       {**self.manifest["tables"], "memo": {"rows": False}}):
            with self.subTest(tables=tables):
                self.assertFalse(night.readable({**self.manifest, "tables": tables}, self.manifest["backup_id"]))
        for part in ("backup_id", "taken_at", "dump", "files", "tables", "facts", "format"):
            with self.subTest(missing=part):
                self.assertFalse(night.readable({k: v for k, v in self.manifest.items() if k != part},
                                                self.manifest["backup_id"]))
        self.assertTrue(night.readable(self.manifest, self.manifest["backup_id"]))

    def test_manifest_counts_unreadable(self):
        self.manifest["tables"]["memo"]["rows"] = "12"
        self.send()
        self.assert_stops_before_the_bench("broken", "backup_incomplete")

    def test_dump_missing(self):
        backup.send(self.work, self.manifest)
        for i in [i for i, f in self.box.files.items() if f["name"] == "memos.dump"]:
            del self.box.files[i]
        self.assert_stops_before_the_bench("broken", "backup_incomplete")

    def test_download_damaged_twice(self):
        self.send()
        self.box.damage = 2
        self.assert_stops_before_the_bench("not_tested", "transfer_failed")

    def test_download_damaged_once(self):
        self.send()
        self.box.damage = 1
        self.drill()
        self.assertEqual(self.runs()[0]["verdict"], "recoverable", self.lines)


class Retry(Night):
    def setUp(self):
        super().setUp()
        self.send()

    def restore(self, what):
        with open(os.path.join(self.bench.dir, "restore"), "w") as f:
            f.write(what)

    def test_wipe_never_proven(self):
        self.restore("fail")
        self.assertEqual(self.drill(), 1)
        [run] = self.runs()
        self.assertEqual((run["verdict"], run["reason"]), ("not_tested", "wipe_not_proven"))
        self.assertEqual(len(run["attempts"]), 2)                                  # one more try, no third
        restores = [c for c in helpers.calls(self.bench.dir) if c[:2] == ["sprite", "restore"]]
        self.assertEqual(len(restores), 2)
        self.assertEqual(self.bench.files(), [])
        self.assertEqual(run["headline"], "Not tested. The wipe of the test machine could not be proven.")

    def test_wipe_proven_the_second_time(self):
        self.restore("fail once")
        self.assertEqual(self.drill(), 0, self.lines)
        [run] = self.runs()
        self.assertEqual((run["verdict"], len(run["attempts"])), ("recoverable", 2))
        self.assertIsNone(run["attempts"][0]["wipe"])

    def test_no_result_once(self):
        original, tries = night.bench_client.attempt, []

        def attempt(*args, **kwargs):
            tries.append(1)
            if len(tries) == 1:
                raise night.bench_client.BenchError("no answer")
            return original(*args, **kwargs)
        with mock.patch.object(night.bench_client, "attempt", attempt):
            self.drill()
        [run] = self.runs()
        self.assertEqual((run["verdict"], len(run["attempts"])), ("recoverable", 2), self.lines)

    def test_no_result_twice(self):
        with mock.patch.object(night.bench_client, "attempt", side_effect=night.bench_client.BenchError("no answer")):
            self.drill()
        [run] = self.runs()
        self.assertEqual((run["verdict"], run["reason"], len(run["attempts"])), ("not_tested", "check_missing", 2))

    def test_not_isolated_is_not_tried_again(self):
        helpers.fake(os.path.dirname(self.bench.env["RD_CURL"]), "curl",
                     "exit 0")                                                      # the internet answers
        self.drill()
        [run] = self.runs()
        self.assertEqual((run["verdict"], run["reason"], len(run["attempts"])), ("not_tested", "bench_not_isolated", 1))
        self.assertEqual(self.bench.files(), [])

    def test_no_clean_checkpoint(self):
        settings.write_json(settings.config_path(), {"timezone": "UTC"})
        self.drill()
        [run] = self.runs()
        self.assertEqual((run["verdict"], run["reason"]), ("not_tested", "wipe_not_proven"))
        self.assertEqual([c for c in helpers.calls(self.bench.dir) if c[:1] == ["sprite"]], [])

    def test_counts_differ_without_facts(self):
        from bench import attempt as bench_attempt
        checks = [bench_attempt.check("restores", "pass"),
                  bench_attempt.check("counts", "fail", "12 of 13 tables match; attachment: missing", 13, 12)]
        checks += [bench_attempt.check(id, "not_checked") for id in ("app_opens", "photo_files", "photos_open")]
        answer = {"state": "done", "checks": checks, "profile": {"tables": {}, "facts": None}, "timings": {}}
        with mock.patch.object(night.bench_client, "attempt", return_value=answer):
            self.drill()
        [run] = self.runs()
        self.assertEqual((run["verdict"], run["reason"]), ("broken", "counts_differ"), self.lines)
        self.assertIsNone(run["attempts"][-1]["facts"]["restored"])
        view = web.public_view(run, self.now)
        self.assertIsNone(view["notes_restored"])
        self.assertTrue(view["headline"].startswith("Broken."), view["headline"])

    def test_odd_box_entry_is_not_the_backups_fault(self):
        original = night.box.backups
        for name in ("manifest.json", "memos.dump"):
            for odd in ({"id": None}, {"size": "12"}, {"sha1": None}, "drop-id"):
                with self.subTest(name=name, odd=odd):
                    def backups():
                        found = original()
                        entry = dict(found[0].files[name])
                        if odd == "drop-id":
                            del entry["id"]
                        else:
                            entry.update(odd)
                        found[0].files[name] = entry
                        return found
                    shutil.rmtree(os.path.join(settings.BASE, "runs"), ignore_errors=True)
                    with mock.patch.object(night.box, "backups", backups):
                        self.drill()
                    [run] = self.runs()
                    self.assertEqual(run["verdict"], "not_tested", (run["reason"], self.lines))
                    self.assertEqual(run["attempts"], [])

    def test_odd_entry_in_a_folder_list_is_box_unavailable(self):
        for entry in (b'{"type": "folder", "name": "2027-01-02T020003Z"}', b'{"type": "file", "id": "5"}'):
            with self.subTest(entry):
                shutil.rmtree(os.path.join(settings.BASE, "runs"), ignore_errors=True)
                self.box.script = [{"match": "/items", "body": b'{"total_count": 1, "entries": [' + entry + b']}'}]
                self.assertEqual(self.drill(), 1)
                [run] = self.runs()
                self.assertEqual((run["state"], run["verdict"], run["reason"]),
                                 ("done", "not_tested", "box_unavailable"), self.lines)

    def test_a_crash_is_recorded(self):
        with mock.patch.object(night.box, "backups", side_effect=RuntimeError("boom")), self.assertRaises(RuntimeError):
            self.drill()
        [run] = self.runs()
        self.assertEqual((run["state"], run["verdict"], run["reason"]), ("done", "not_tested", "interrupted"))


def utc(text):
    return dt.datetime.fromisoformat(text).replace(tzinfo=dt.timezone.utc)


class BoxAtItsWorst(Night):
    def setUp(self):
        super().setUp()
        helpers.use(self, {"RD_BOX_PATIENCE_S": "900", "RD_BOX_FIRST_WAIT_S": "2", "RD_BOX_LONGEST_WAIT_S": "30"})

    def test_back_after_70_seconds(self):
        self.send()
        self.box.outage = lambda: 500 if self.clock.now < 70 else None
        self.assertEqual(self.drill(), 0, self.lines)
        [run] = self.runs()
        self.assertEqual((run["verdict"], run["reason"], run["report_saved"]), ("recoverable", "ok", True), self.lines)
        self.assertGreaterEqual(self.clock.now, 70)

    def test_never_back(self):
        self.send()
        self.box.outage = lambda: 500
        self.assertEqual(self.drill(), 1)
        [run] = self.runs()
        self.assertEqual((run["verdict"], run["reason"]), ("not_tested", "box_unavailable"))
        self.assertEqual(run["headline"], "Not tested. Box could not be reached.")
        self.assertIn("box       not reached: Box did not answer in 900 s", "\n".join(self.lines))
        self.assertFalse(run["report_saved"])                      # and the report waited as long, once
        self.assertTrue(2 * 870 <= self.clock.now <= 2 * 900, self.clock.now)
        self.assertEqual(self.bench.restores, 1)                   # only the test's own: the bench wasn't touched

    def test_sign_in_refused(self):
        self.send()
        for status in (401, 403, 404):
            with self.subTest(status):
                shutil.rmtree(os.path.join(settings.BASE, "runs"), ignore_errors=True)
                self.box.outage = lambda: status
                self.assertEqual(self.drill(), 1)
                [run] = self.runs()
                self.assertEqual((run["verdict"], run["reason"]), ("not_tested", "box_signin"))
                self.assertEqual(self.clock.slept, [])             # at once, without waiting

    def test_a_missed_backup(self):
        self.send()                                                # yesterday afternoon's, by hand
        taken = settings.unstamp(self.manifest["backup_id"])
        self.now = taken + dt.timedelta(hours=13)
        self.config(backup_at=(taken + dt.timedelta(hours=10)).strftime("%H:%M"))
        self.assertEqual(self.drill(), 0)
        [run] = self.runs()
        self.assertEqual((run["verdict"], run["reason"]), ("no_backup", "none_arrived"))
        self.assertEqual(run["headline"], f"No backup arrived. The newest one that works is from {self.taken_words()}.")
        self.assertEqual(self.clock.slept, [300])                  # it looked once more, 5 minutes later
        self.assertIsNone(run.get("backup_id"))                    # yesterday's is not tonight's backup
        self.assertEqual(([a["backup_id"] for a in run["attempts"]], self.bench.restores), ([self.manifest["backup_id"]], 2))
        self.assertEqual(run["last_proven"]["backup_id"], self.manifest["backup_id"])

    def test_late_by_minutes(self):
        self.clock.on_sleep = lambda seconds: self.send() if seconds == 300 else None
        self.assertEqual(self.drill(), 0, self.lines)
        self.assertEqual(self.runs()[0]["verdict"], "recoverable", self.lines)
        self.assertEqual(self.clock.slept, [300])

    def test_manifest_late_by_minutes(self):
        self.send()
        [m] = [i for i, f in self.box.files.items() if f["name"] == "manifest.json"]
        manifest = self.box.files.pop(m)
        self.clock.on_sleep = lambda seconds: self.box.files.update({m: manifest})
        self.drill()
        self.assertEqual(self.runs()[0]["verdict"], "recoverable", self.lines)

    def test_unfinished_upload(self):
        self.send()                                                # 27 hours old when the drill runs
        taken = settings.unstamp(self.manifest["backup_id"])
        self.now = taken + dt.timedelta(hours=27)
        due = taken + dt.timedelta(hours=24)
        self.config(backup_at=due.strftime("%H:%M"))
        backups = self.box.folder_named("restore-drill", "backups")
        self.box.add_file("memos.dump", self.box.add_folder(settings.stamp(due + dt.timedelta(seconds=3)), backups), b"x")
        self.drill()
        [run] = self.runs()
        self.assertEqual((run["verdict"], run["reason"]), ("no_backup", "unfinished_upload"))
        self.assertEqual(run["headline"], "No backup arrived. An upload started but did not finish. "
                                          f"The newest one that works is from {self.taken_words()}.")
        self.assertEqual(self.clock.slept, [300])

    def config(self, **values):
        settings.write_json(settings.config_path(), {**settings.load_config(), **values})


class Rehearse(Night):
    def setUp(self):
        super().setUp()
        self.send()

    def contents(self):
        return json.dumps([self.box.folders, {i: {**f, "data": f["data"].hex()} for i, f in self.box.files.items()}])

    def rehearse(self, pretend):
        before, self.asked = self.contents(), len(self.box.requests)
        code = self.drill("--pretend", pretend, kind="rehearsal")
        [run] = self.runs()
        self.assertEqual(self.contents(), before)                  # pretending writes nothing to Box
        self.assertEqual((run["kind"], run["planted"], run["report_saved"]), ("rehearsal", pretend, None))
        self.assertEqual(code, 1 if run["verdict"] == "not_tested" else 0)
        return run

    def test_box_down(self):
        run = self.rehearse("box_down")
        self.assertEqual(run["headline"], "Not tested. Box could not be reached.")
        self.assertEqual(self.box.requests[self.asked:], [])     # Box isn't even asked
        self.assertEqual(self.bench.restores, 1)

    def test_no_backup(self):
        run = self.rehearse("no_backup")
        self.assertEqual((run["headline"], run["reason"]), (f"No backup arrived. The newest one that works is from "
                                                            f"{self.taken_words()}.", "none_arrived"))
        self.assertEqual(run["started_at"], ledger.iso(self.now))  # only the backup's clock moves on
        self.assertEqual(self.bench.restores, 2)                   # it walked back, as on a real night without one

    def test_bench_open(self):
        run = self.rehearse("bench_open")
        self.assertEqual(run["headline"], "Not tested. The test machine was not offline.")
        [attempt] = run["attempts"]
        self.assertTrue(attempt["wipe"]["marker_gone"])            # the wipe was real
        self.assertEqual(attempt["isolation"], {"internet": "open", "connections": 0})
        self.assertEqual(self.bench.files(), [])                   # nothing sent to a bench that isn't offline
        self.assertIn("planted", "\n".join(self.lines))

    def test_never_the_headline_or_a_night(self):
        self.rehearse("bench_open")
        with mock.patch.object(settings, "now", return_value=self.now):
            state = web.state()
        self.assertEqual((state["headline"], state["nights"]), ("Nothing has been tested yet.", []))


class Report(Night):
    def setUp(self):
        super().setUp()
        self.send()

    def reports(self):
        folder = self.box.folder_named("restore-drill", "reports")
        return sorted(f["name"] for f in self.box.files.values() if f["parent"] == folder)

    def test_saved(self):
        self.drill()
        [run] = self.runs()
        self.assertTrue(run["report_saved"])
        self.assertEqual(self.reports(), [run["run_id"] + ".md"])
        [report] = [f["data"].decode() for f in self.box.files.values() if f["name"] == run["run_id"] + ".md"]
        self.assertEqual(report, ledger.markdown(run))
        self.assertNotIn(helpers.SECRET_WORD, report)

    def test_box_fails_at_the_end(self):
        original = night.bench_client.attempt

        def attempt(*args, **kwargs):
            answer = original(*args, **kwargs)
            self.box.outage = lambda: 500                          # Box goes down while the bench works
            return answer
        with mock.patch.object(night.bench_client, "attempt", attempt):
            self.assertEqual(self.drill(), 0)
        [run] = self.runs()
        self.assertEqual((run["verdict"], run["report_saved"]), ("recoverable", False))
        self.assertEqual(self.reports(), [])
        with mock.patch.object(settings, "now", return_value=self.now):
            self.assertTrue(web.state()["report_saved"] is False)
        self.box.outage = lambda: None
        self.drill()                                               # the next run saves the missing report
        first, second = self.runs()
        self.assertEqual((first["verdict"], first["report_saved"], second["report_saved"]), ("recoverable", True, True))
        self.assertEqual(self.reports(), sorted([first["run_id"] + ".md", second["run_id"] + ".md"]))

    def test_second_chance_saves_the_missing_report(self):
        self.box.outage = lambda: 500
        helpers.use(self, {"RD_BOX_PATIENCE_S": "5"})
        self.now = settings.unstamp(self.manifest["backup_id"]) + dt.timedelta(hours=1)
        self.drill(kind="nightly")                                 # Box is down from the start: Not tested
        self.box.outage = lambda: None
        self.drill(kind="second_chance")                           # tries again, and succeeds
        nightly, second = self.runs()
        self.assertEqual((nightly["verdict"], second["verdict"]), ("not_tested", "recoverable"))
        self.now += dt.timedelta(minutes=10)
        ledger.save({**second, "report_saved": False})             # as if Box failed at its end
        restores = self.bench.restores
        self.assertEqual(self.drill(kind="second_chance"), 0)      # already done tonight: no bench, but the report
        self.assertEqual(self.bench.restores, restores)
        self.assertEqual(len(self.runs()), 2)
        self.assertTrue(self.runs()[1]["report_saved"])
        self.assertIn(second["run_id"] + ".md", self.reports())

    def test_a_later_unfinished_upload_is_in_the_report(self):
        backups = self.box.folder_named("restore-drill", "backups")
        later = settings.stamp(settings.unstamp(self.manifest["backup_id"]) + dt.timedelta(minutes=30))
        self.box.add_file("memos.dump", self.box.add_folder(later, backups), b"x")
        self.drill()
        [run] = self.runs()
        self.assertEqual((run["verdict"], run["later_unfinished"]), ("recoverable", [later]), self.lines)
        [report] = [f["data"].decode() for f in self.box.files.values() if f["name"] == run["run_id"] + ".md"]
        self.assertIn(f"- A later upload did not finish: {later}", report)
        with mock.patch.object(settings, "now", return_value=self.now):
            self.assertNotIn(later, json.dumps(web.state()))           # the report only, not the page

    def test_two_runs_in_one_second(self):
        self.drill()
        self.drill()
        first, second = self.runs()
        self.assertEqual(second["run_id"], first["run_id"] + "-2")
        self.assertEqual(self.reports(), sorted([first["run_id"] + ".md", second["run_id"] + ".md"]))


class Killed(BaseException):
    """Stands in for a kill: nothing after it is written, not even by finally."""


class KilledAtEveryStage(Night):
    def setUp(self):
        super().setUp()
        self.send()

    def kill(self, where, name, *argv, kind="manual"):
        real_save, killed = ledger.save, []

        def save(run):
            if not killed:
                real_save(run)

        def boom(*args, **kwargs):
            killed.append(1)
            raise Killed()
        with mock.patch.object(where, name, boom), mock.patch.object(ledger, "save", save), self.assertRaises(Killed):
            self.drill(*argv, kind=kind)

    def test_each_stage(self):
        stages = [(night.box, "backups"), (night, "download"), (night.bench_client, "wipe_and_isolate"),
                  (night.bench_client, "send_files"), (night.bench_client, "attempt")]
        for where, name in stages:
            with self.subTest(name):
                shutil.rmtree(os.path.join(settings.BASE, "runs"), ignore_errors=True)
                self.now += dt.timedelta(minutes=1)                # new run IDs, so new report names
                self.kill(where, name)
                [killed] = self.runs()
                self.assertEqual(killed["state"], "running")
                self.drill()
                killed, after = self.runs()
                self.assertEqual((killed["state"], killed["verdict"], killed["reason"]),
                                 ("done", "not_tested", "interrupted"), name)
                self.assertEqual(after["verdict"], "recoverable", self.lines)
                self.assertTrue(killed["report_saved"])            # the next run saved its report too

    def test_during_the_pause(self):
        self.kill(self.clock, "sleep", "--pause", "90", kind="rehearsal")
        self.drill()
        self.assertEqual([r["reason"] for r in self.runs()], ["interrupted", "ok"])

    def test_while_the_report_is_saved(self):
        self.kill(ledger, "save_report")
        [run] = self.runs()
        self.assertEqual((run["state"], run["verdict"], run["report_saved"]), ("done", "recoverable", False))
        self.drill()
        first, _ = self.runs()
        self.assertEqual((first["verdict"], first["report_saved"]), ("recoverable", True))     # verdict kept

    def test_while_the_last_good_record_is_saved(self):
        self.kill(ledger, "save_last_good")
        [run] = self.runs()
        self.assertEqual((run["state"], run["verdict"], run["last_proven"]), ("done", "recoverable", None))
        self.drill()                                                # the next run records it
        self.assertEqual(ledger.last_good()["backup_id"], self.manifest["backup_id"])


class Schedule(unittest.TestCase):
    """night.main with the drill itself stood in: which runs go ahead, and what they leave behind."""

    def setUp(self):
        self.box = helpers.SmallBox(self)
        self.dir = helpers.workdir(self)
        helpers.use(self, {"RD_BASE": os.path.join(self.dir, "rd-data"), "RD_BOX_PATIENCE_S": "1",
                           "RD_BOX_FIRST_WAIT_S": "0.01", "RD_BOX_LONGEST_WAIT_S": "0.05"})
        patcher = mock.patch.object(settings, "SPRITE_ENV", helpers.sprite_env(self.dir))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.config(timezone="UTC")
        self.drilled, self.result = [], ("recoverable", "ok")

        def drill(run, pretend=None):
            self.drilled.append((run["kind"], pretend))
            run["verdict"], run["reason"] = self.result
        patcher = mock.patch.object(night, "drill", drill)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.clock = helpers.FakeTime()

    def config(self, **values):
        settings.write_json(settings.config_path(), {"clean_checkpoint": "v1", "backup_at": "02:00",
                                                     "drill_at": "05:00", **values})

    def main(self, at, *argv):
        with mock.patch.object(settings, "now", return_value=utc(at)), mock.patch.object(night, "time", self.clock), \
                redirect_stdout(io.StringIO()) as out:
            code = night.main(list(argv))
        self.lines = out.getvalue().splitlines()
        return code

    def earlier(self, kind, started, verdict_="recoverable", reason="ok", state="done"):
        """A run of KIND that started at STARTED (UTC, or with its own offset)."""
        start = utc(started)
        run = {"format": 1, "run_id": settings.stamp(start), "kind": kind, "state": state,
               "started_at": ledger.iso(start.astimezone(dt.timezone.utc)), "verdict": verdict_, "reason": reason,
               "attempts": []}
        ledger.save(run)
        return run

    def runs(self):
        return [run for _, run in reversed(list(ledger._records()))]

    def test_second_chance_after_a_verdict(self):
        self.earlier("nightly", "2027-01-02T05:00:02")
        self.assertEqual(self.main("2027-01-02T06:07:00", "--kind", "second_chance"), 0)
        self.assertEqual(self.drilled, [])
        self.assertEqual(len(self.runs()), 1)                   # no record of its own
        self.assertEqual(helpers.calls(self.dir)[0], ["keep-awake", "--for", "15m"])
        self.assertNotIn(["sprite", "restore", "drill-bench", "v1"], helpers.calls(self.dir))

    def test_second_chance_after_each_other_verdict(self):
        for verdict_, reason in (("broken", "restore_failed"), ("no_backup", "none_arrived"),
                                 ("looks_wrong", "looks_wrong")):
            with self.subTest(verdict_):
                shutil.rmtree(os.path.join(settings.BASE, "runs"), ignore_errors=True)
                self.earlier("nightly", "2027-01-02T05:00:02", verdict_, reason)
                self.assertEqual(self.main("2027-01-02T06:07:00", "--kind", "second_chance"), 0)
                self.assertEqual(self.drilled, [])

    def test_second_chance_after_not_tested(self):
        self.earlier("nightly", "2027-01-02T05:00:02", "not_tested", "box_unavailable")
        self.assertEqual(self.main("2027-01-02T06:07:00", "--kind", "second_chance"), 0)
        self.assertEqual(self.drilled, [("second_chance", None)])

    def test_second_chance_twice(self):
        self.earlier("nightly", "2027-01-02T05:00:02", "not_tested", "box_unavailable")
        self.earlier("second_chance", "2027-01-02T06:07:01")          # a late catch-up must not run it again
        self.main("2027-01-02T06:40:00", "--kind", "second_chance")
        self.assertEqual(self.drilled, [])

    def test_second_chance_after_a_killed_nightly(self):
        self.earlier("nightly", "2027-01-02T05:00:02", None, None, state="running")
        self.main("2027-01-02T06:07:00", "--kind", "second_chance")
        self.assertEqual(self.drilled, [("second_chance", None)])
        killed = self.runs()[0]
        self.assertEqual((killed["state"], killed["verdict"], killed["reason"]), ("done", "not_tested", "interrupted"))

    def test_yesterday_does_not_count(self):
        self.earlier("nightly", "2027-01-01T05:00:02")
        self.earlier("second_chance", "2027-01-02T01:59:59")            # before the latest 02:00: yesterday's night
        self.main("2027-01-02T06:07:00", "--kind", "second_chance")
        self.assertEqual(self.drilled, [("second_chance", None)])

    def test_from_the_latest_two_oclock_on(self):
        self.earlier("nightly", "2027-01-02T02:00:00")
        self.main("2027-01-02T06:07:00", "--kind", "second_chance")
        self.assertEqual(self.drilled, [])

    def test_by_hand_does_not_count(self):
        for kind in ("manual", "rehearsal", "gate", "wipe_check"):
            self.earlier(kind, "2027-01-02T05:30:00")
        self.main("2027-01-02T06:07:00", "--kind", "second_chance")
        self.assertEqual(self.drilled, [("second_chance", None)])

    def test_tonight_in_another_zone(self):
        # 02:00 in Auckland is 13:00 UTC the day before, in its summer: that night began on 1 January, UTC
        self.config(timezone="Pacific/Auckland")
        self.earlier("nightly", "2027-01-01T16:00:02")                # 05:00:02 on 2 January, in Auckland
        self.main("2027-01-01T17:07:00", "--kind", "second_chance")
        self.assertEqual(self.drilled, [])
        shutil.rmtree(os.path.join(settings.BASE, "runs"))
        self.earlier("nightly", "2027-01-01T12:59:00")                # 01:59 there: the night before
        self.main("2027-01-01T17:07:00", "--kind", "second_chance")
        self.assertEqual(self.drilled, [("second_chance", None)])

    def test_tonight_across_summer_time(self):
        # London's clocks go from 01:00 to 02:00 on 28 March 2027; New York's from 02:00 to 03:00 on 14 March,
        # so 02:00 doesn't happen there that night
        for zone, nightly, second in (("Europe/London", "2027-03-28T04:00:02", "2027-03-28T05:07:00"),
                                      ("America/New_York", "2027-03-14T09:00:02", "2027-03-14T10:07:00")):
            with self.subTest(zone):
                shutil.rmtree(os.path.join(settings.BASE, "runs"), ignore_errors=True)
                self.config(timezone=zone)
                self.earlier("nightly", nightly)                          # 05:00:02 in summer time
                self.main(second, "--kind", "second_chance")
                self.assertEqual(self.drilled, [])

    def test_the_nightly_always_runs(self):
        self.earlier("nightly", "2027-01-02T05:00:02")
        self.main("2027-01-02T05:30:00", "--kind", "nightly")
        self.assertEqual(self.drilled, [("nightly", None)])

    def test_a_killed_run_is_marked_when_the_next_starts(self):
        killed = self.earlier("manual", "2027-01-02T03:00:00", None, None, state="running")
        self.assertEqual(self.main("2027-01-02T05:00:02", "--kind", "nightly"), 0)
        [old, new] = self.runs()
        self.assertEqual(old["run_id"], killed["run_id"])
        self.assertEqual((old["state"], old["verdict"], old["reason"]), ("done", "not_tested", "interrupted"))
        self.assertEqual((new["kind"], new["state"], new["verdict"]), ("nightly", "done", "recoverable"))

    def test_not_while_another_drill_runs(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith("RD_")} | {"RD_BASE": settings.BASE}
        holder = subprocess.Popen([sys.executable, "-c", "import time\nfrom agent import ledger\n"
                                   "with ledger.lock():\n    r = ledger.open_run('manual')\n    print(flush=True)\n"
                                   "    time.sleep(60)"], cwd=helpers.ROOT, env=env, stdout=subprocess.PIPE)
        self.addCleanup(holder.wait)
        self.addCleanup(holder.kill)
        holder.stdout.readline()
        self.assertEqual(self.main("2027-01-02T05:00:02", "--kind", "nightly"), 1)
        self.assertIn("another drill is running", "\n".join(self.lines))
        self.assertEqual(self.drilled, [])
        [live] = self.runs()
        self.assertEqual((live["kind"], live["state"]), ("manual", "running"))       # left alone

    def test_wrong_use(self):
        for argv in (["--kind", "rehearsal", "--pretend", "everything_fine"], ["--kind", "nightly", "--pretend", "box_down"],
                     ["--kind", "second_chance", "--pretend", "no_backup"], ["--kind", "wipe_check"],
                     ["--kind", "manual", "--pause", "90"], ["--kind", "nightly", "--pause", "90"],
                     ["--kind", "rehearsal", "--pause", "0"], ["--kind", "rehearsal", "--pause", "-5"],
                     ["--kind", "rehearsal", "--pause", "x"]):
            with self.subTest(argv), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as caught:
                self.main("2027-01-02T05:00:02", *argv)
            self.assertEqual(caught.exception.code, 2)
        self.assertEqual((self.runs(), self.drilled, helpers.calls(self.dir)), ([], [], []))

    def test_a_pause_in_a_rehearsal(self):
        during = []
        self.clock.on_sleep = lambda s: during.append((s, list(helpers.calls(self.dir)), self.runs()[0]["state"]))
        self.assertEqual(self.main("2027-01-02T09:00:00", "--kind", "rehearsal", "--pause", "90"), 0)
        [(seconds, calls, state)] = during
        self.assertEqual((seconds, calls, state), (90, [["keep-awake", "--for", "15m"]], "running"))   # held awake
        self.assertEqual(helpers.calls(self.dir)[-1], ["keep-awake", "--release"])
        self.assertEqual(self.drilled, [("rehearsal", None)])
        self.assertIn("pause     90 s", "\n".join(self.lines))


class BenchAnswers(unittest.TestCase):
    """bench_client.attempt against a stand-in bench: an odd answer is no result, never a crash."""

    def answer(self, start, result=None):
        class Handler(helpers.Quiet):
            def do_POST(self):
                self.reply(202, start)

            def do_GET(self):
                self.reply(200, result)

            def reply(self, status, body):
                data = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
        url = f"http://127.0.0.1:{helpers.serve(self, Handler).server_port}"
        helpers.use(self, {"RD_BENCH_URL": url, "RD_POLL_S": "0.01", "RD_ATTEMPT_PATIENCE_S": "0.3"})
        return night.bench_client.attempt

    GOOD = {"state": "done", "checks": [{"id": "restores", "status": "pass"}], "timings": {"restore_db_s": 1},
            "profile": {"tables": {}, "facts": None}}

    def test_what_is_only_shown_never_costs_the_result(self):
        for extra in ({"usual_check": None}, {"usual_check": {"list_exit": "0"}}, {"arrived": None}, {"arrived": "x"},
                      {"usual_check": [], "arrived": {"memo": "many"}}):
            answer = {**self.GOOD, **extra}
            self.assertEqual(self.answer({"attempt_id": "a1"}, answer)(), answer)

    def test_good(self):
        self.assertEqual(self.answer({"attempt_id": "a1"}, self.GOOD)(), self.GOOD)

    def test_odd_starts(self):
        for start in (b"not json", [], "a1", {}, {"attempt_id": 5}, {"attempt_id": "../x"}):
            with self.subTest(start):
                with self.assertRaises(night.bench_client.BenchError):
                    self.answer(start, self.GOOD)()

    def test_odd_results(self):
        for change in ({"timings": []}, {"timings": None}, {"checks": "x"}, {"checks": [None]}, {"checks": [{}]},
                       {"checks": [{"id": 1, "status": "pass"}]}, {"checks": [{"id": "restores", "status": []}]},
                       {"profile": []}, {"profile": {"facts": "x"}}):
            with self.subTest(change):
                with self.assertRaises(night.bench_client.BenchError):
                    self.answer({"attempt_id": "a1"}, {**self.GOOD, **change})()


class PhotoNight(Night):
    """Slice 4: the bench checks the photo files with the recipe it is sent."""

    def photo_files(self, run):
        return [c for c in run["attempts"][-1]["checks"] if c["id"] == "photo_files"]

    def test_the_photo_files_are_checked(self):
        sent = self.sent_recipes()
        self.send()
        self.assertEqual(self.drill(), 0, self.lines)
        [run] = self.runs()
        self.assertEqual((run["verdict"], run["reason"]), ("recoverable", "ok"), self.lines)
        [photos] = self.photo_files(run)
        self.assertEqual((photos["status"], photos["expected"], photos["actual"]), ("pass", 3, 3))
        self.assertEqual(sent, [helpers.DEFAULT_RECIPE])               # no last proven one yet: the default
        self.assertEqual(run["attempts"][-1]["recipe_origin"], "default")
        view = web.public_view(run, self.now)
        self.assertEqual((view["photos_expected"], view["photos_found"]), (3, 3))

    def test_a_list_means_the_check_must_have_run(self):
        from bench import attempt as bench_attempt
        checks = [bench_attempt.check("restores", "pass"), bench_attempt.check("counts", "pass")]
        checks += [bench_attempt.check(id, "not_checked") for id in ("app_opens", "photo_files", "photos_open")]
        answer = {"state": "done", "checks": checks, "timings": {}, "usual_check": {"list_exit": 0},
                  "profile": {"tables": self.manifest["tables"], "facts": self.manifest["facts"]}}
        self.send()
        with mock.patch.object(night.bench_client, "attempt", return_value=answer):
            self.drill()
        [run] = self.runs()
        self.assertEqual((run["verdict"], run["reason"]), ("not_tested", "check_missing"), self.lines)

    def test_a_backup_from_before_the_photo_check(self):
        del self.manifest["photos"]
        self.send()
        self.assertEqual(self.drill(), 0, self.lines)
        [run] = self.runs()
        self.assertEqual((run["verdict"], run["reason"]), ("recoverable", "ok"), self.lines)
        self.assertEqual([c["status"] for c in self.photo_files(run)], ["not_checked"])
        self.assertIsNone(web.public_view(run, self.now)["photos_found"])       # nothing is claimed about the photos


class BenchRecipe(unittest.TestCase):
    """Slice 4: bench_client.attempt sends the recipe it is given."""

    def test_sent(self):
        posted = []

        class Handler(helpers.Quiet):
            def do_POST(self):
                posted.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                self.send(202, b'{"attempt_id": "a1"}')

            def do_GET(self):
                self.send(200, json.dumps(BenchAnswers.GOOD).encode())
        url = f"http://127.0.0.1:{helpers.serve(self, Handler).server_port}"
        helpers.use(self, {"RD_BENCH_URL": url, "RD_POLL_S": "0.01", "RD_ATTEMPT_PATIENCE_S": "2"})
        person = {**helpers.DEFAULT_RECIPE, "origin": "person"}
        self.assertEqual(night.bench_client.attempt(person), BenchAnswers.GOOD)
        self.assertEqual(posted, [{"recipe": person, "keep_open": False}])


class DemoSeed(unittest.TestCase):
    """ops.demo seed against the real Memos, on a copy of the seeded database (which already has a token)."""

    def setUp(self):
        self.db, data = helpers.memos_db(self)
        helpers.use(self, {"RD_MEMOS": os.environ["RD_TEST_MEMOS"], "RD_MEMOS_DB": self.db,
                           "RD_OWNER_PASSWORD": os.path.join(helpers.workdir(self), "owner-password")})
        self.data = data

    def start(self):
        copy = memos.start(self.db, self.data, helpers.free_port())
        self.addCleanup(memos.stop, copy)
        helpers.use(self, {"RD_MEMOS_URL": copy.url})
        return copy

    def seed(self, *args):
        with redirect_stdout(io.StringIO()) as out:
            code = demo.main(["seed", *args])
        self.output = out.getvalue()
        return code

    def count(self, sql):
        return int(helpers.sql(sql, self.db))

    def tokens(self):
        return helpers.sql("SELECT value FROM user_setting WHERE key = 'PERSONAL_ACCESS_TOKENS'", self.db).strip()

    def test_stops_if_the_account_has_a_token(self):
        self.start()
        before, notes = self.tokens(), self.count("SELECT count(*) FROM memo")
        self.assertEqual(self.seed("--notes", "3", "--photos", "1"), 1)
        self.assertIn("already has a token", self.output)
        self.assertEqual((self.tokens(), self.count("SELECT count(*) FROM memo")), (before, notes))

    def test_seed_and_remove_its_token(self):
        helpers.sql("DELETE FROM user_setting WHERE key = 'PERSONAL_ACCESS_TOKENS'", self.db)
        self.start()
        notes, photos = self.count("SELECT count(*) FROM memo"), self.count("SELECT count(*) FROM attachment")
        self.assertEqual(self.seed("--notes", "5", "--photos", "2"), 0, self.output)
        self.assertEqual(self.count("SELECT count(*) FROM memo"), notes + 5)
        self.assertEqual(self.count("SELECT count(*) FROM attachment WHERE memo_id IS NOT NULL"), photos + 2)
        self.assertEqual(self.count(f"SELECT count(*) FROM memo WHERE content LIKE '%{helpers.SECRET_WORD}%'"), 2)
        self.assertEqual(self.tokens(), "")                                   # its own token is gone
        general = json.loads(helpers.sql("SELECT value FROM system_setting WHERE name = 'GENERAL'", self.db))
        self.assertIs(general["disallowUserRegistration"], True)
        self.assertNotIn(helpers.SECRET_WORD, self.output)
        times = helpers.sql("SELECT created_ts FROM memo ORDER BY id DESC LIMIT 5", self.db).split()
        self.assertGreater(len(set(times)), 1)                                # dated over the past days
        self.assertTrue(all(int(t) < time.time() for t in times))

    def test_token_removed_when_memos_goes_away(self):
        helpers.sql("DELETE FROM user_setting WHERE key = 'PERSONAL_ACCESS_TOKENS'", self.db)
        helpers.use(self, {"RD_MEMOS_URL": f"http://127.0.0.1:{helpers.free_port()}", "RD_MEMOS_PATIENCE_S": "0.3"})
        self.assertEqual(self.seed("--notes", "3", "--photos", "1"), 1)
        self.assertEqual(self.tokens(), "")

    def test_keeps_a_token_the_owner_added_meanwhile(self):
        helpers.sql("DELETE FROM user_setting WHERE key = 'PERSONAL_ACCESS_TOKENS'", self.db)
        token = memos.add_token(self.db, live=True)
        helpers.sql("UPDATE user_setting SET value = jsonb_set(value::jsonb, '{tokens}', value::jsonb->'tokens' || "
                    "'[{\"tokenId\": \"mine\", \"tokenHash\": \"x\"}]')::text WHERE key = 'PERSONAL_ACCESS_TOKENS'",
                    self.db)
        memos.drop_token(self.db)
        self.assertIsNotNone(token)
        self.assertEqual([t["tokenId"] for t in json.loads(self.tokens())["tokens"]], ["mine"])

    def test_no_account(self):
        helpers.sql('DELETE FROM user_setting; DELETE FROM memo_relation; DELETE FROM memo; DELETE FROM attachment; '
                    'DELETE FROM "user"', self.db)
        self.start()
        self.assertEqual(self.seed("--notes", "1", "--photos", "0"), 1)
        self.assertIn("no account", self.output)

    def test_create_owner(self):
        db = helpers.fresh_db(self)
        copy = memos.start(db, os.path.join(helpers.workdir(self), "data"), helpers.free_port())
        self.addCleanup(memos.stop, copy)
        helpers.use(self, {"RD_MEMOS_URL": copy.url, "RD_MEMOS_DB": db})
        self.assertEqual(self.seed("--create-owner", "--notes", "2", "--photos", "1"), 0, self.output)
        path = settings.OWNER_PASSWORD
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        with open(path) as f:
            password = f.read().strip()
        self.assertGreaterEqual(len(password), 16)
        self.assertNotIn(password, self.output)                            # read only there, never printed
        self.assertEqual(helpers.sql("SELECT username, role FROM \"user\"", db).strip(), "owner|ADMIN")
        self.assertEqual(int(helpers.sql("SELECT count(*) FROM memo", db)), 2)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(demo.main(["seed", "--create-owner", "--notes", "0", "--photos", "0"]), 1)   # not twice
        with open(path) as f:
            self.assertEqual(f.read().strip(), password)


class MemosCall(unittest.TestCase):
    def test_waits_on_429(self):
        answers = [429, 429, 200]

        class Handler(helpers.Quiet):
            def do_GET(self):
                status = answers.pop(0)
                self.send_response(status)
                self.send_header("Retry-After", "0")
                body = b'{"ok": true}' if status == 200 else b"slow down"
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
        url = f"http://127.0.0.1:{helpers.serve(self, Handler).server_port}"
        self.assertEqual(memos.call(url, "/x"), {"ok": True})
        self.assertEqual(answers, [])


class MemosServe(unittest.TestCase):
    def test_serve(self):
        db = helpers.fresh_db(self)
        port = helpers.free_port()
        env = {k: v for k, v in os.environ.items() if not k.startswith("RD_")}
        env |= {"RD_MEMOS": os.environ["RD_TEST_MEMOS"], "RD_MEMOS_DB": db, "RD_PG_BIN": os.environ["RD_TEST_PG_BIN"],
                "RD_MEMOS_DATA": os.path.join(helpers.workdir(self), "data"), "RD_MEMOS_PORT": str(port),
                "RD_LISTEN_HOST": "127.0.0.1"}
        proc = subprocess.Popen([sys.executable, "-m", "common.memos", "serve"], cwd=helpers.ROOT, env=env,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(proc.wait)
        self.addCleanup(proc.terminate)
        for _ in range(200):
            try:
                self.assertEqual(helpers.get(f"http://127.0.0.1:{port}/healthz")[0], 200)
                return
            except OSError:
                time.sleep(0.05)
        self.fail("Memos did not start")


if __name__ == "__main__":
    unittest.main()
