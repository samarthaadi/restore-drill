"""Slice 3: an emptied app is caught, and the record of the last proven backup is never guessed at."""
import datetime as dt
import json
import os
import shutil
import unittest
from unittest import mock

from agent import ledger, night, verdict, web
from app import backup
from common import box, settings
from tests import helpers, test_walk_back

NO_NOTES, NO_ADMIN = "There are no notes.", "There is no active admin."


def copy(notes=12, admins=1, memo=13, attachment=3, user=1, **facts):
    """What a backup holds, as the manifest and the bench's profile say it."""
    return {"tables": {"memo": {"rows": memo, "columns": {}}, "attachment": {"rows": attachment, "columns": {}},
                       "user": {"rows": user, "columns": {}}, "reaction": {"rows": 0, "columns": {}}},
            "facts": {"notes": notes, "photos": 3, "empty_notes": 0, "active_admins": admins, **facts}}


class Emptied(unittest.TestCase):
    def test_an_ordinary_day(self):
        self.assertEqual(verdict.emptied(copy(), copy()), [])
        self.assertEqual(verdict.emptied(copy(), copy(notes=14, memo=15, attachment=4, user=2)), [])

    def test_fewer_is_not_empty(self):
        self.assertEqual(verdict.emptied(copy(), copy(notes=1, memo=1, attachment=1)), [])      # slice 6 judges that

    def test_no_last_proven_one_yet(self):
        self.assertEqual(verdict.emptied(None, copy()), [])
        self.assertEqual(verdict.emptied(None, copy(attachment=0)), [])            # perhaps there never were any
        self.assertEqual(verdict.emptied(None, copy(notes=0)), [NO_NOTES])
        self.assertEqual(verdict.emptied(None, copy(admins=0)), [NO_ADMIN])
        self.assertEqual(verdict.emptied(None, copy(notes=0, admins=0)), [NO_NOTES, NO_ADMIN])

    def test_emptied(self):
        self.assertEqual(verdict.emptied(copy(), copy(notes=0, memo=0, attachment=0)),
                         [NO_NOTES, "Notes and comments: 13 in the last good backup, none now.",
                          "Attachments: 3 in the last good backup, none now."])
        self.assertEqual(verdict.emptied(copy(), copy(admins=0, user=0)),
                         [NO_ADMIN, "Accounts: 1 in the last good backup, none now."])
        self.assertEqual(verdict.emptied(copy(), copy(attachment=0)), ["Attachments: 3 in the last good backup, none now."])

    def test_a_table_that_is_gone_is_empty(self):
        new = copy()
        del new["tables"]["attachment"]
        self.assertEqual(verdict.emptied(copy(), new), ["Attachments: 3 in the last good backup, none now."])

    def test_a_table_that_was_empty_or_missing_before(self):
        self.assertEqual(verdict.emptied(copy(attachment=0), copy(attachment=0)), [])
        old = copy()
        del old["tables"]["attachment"]
        self.assertEqual(verdict.emptied(old, copy(attachment=0)), [])

    def test_other_tables_may_empty(self):
        old = copy()
        old["tables"]["reaction"]["rows"] = 5
        self.assertEqual(verdict.emptied(old, copy()), [])


class EmptiedNight(test_walk_back.Nights):
    def emptied(self, sql, days=0):
        """A backup of the notes app after SQL went over it, as it would be made that night."""
        db, _ = helpers.memos_db(self)
        helpers.sql(sql, db)
        work = helpers.workdir(self)
        manifest = backup.make(work, db)
        helpers.sql(f"DROP DATABASE {db} WITH (FORCE)")
        return self.add(days, source=(work, manifest))

    ALL_NOTES = "TRUNCATE memo, attachment, memo_relation, memo_share, reaction RESTART IDENTITY CASCADE"

    def looks(self, run):
        return [c["status"] for c in run["attempts"][-1]["checks"] if c["id"] == "looks_like_last_proven"]

    def assert_looks_wrong(self, run, findings, walked=""):
        self.assert_verdict(run, "looks_wrong", "looks_wrong")
        self.assertEqual((run["findings"], self.looks(run), self.code), (findings, ["fail"], 0))
        self.assertEqual(run["headline"], "Restores, but looks wrong. It does not look like the last good backup." + walked)
        self.assertEqual(len(run["attempts"]), 1)
        if not walked:                                            # Restore already has the last proven one: no walk back
            self.assertIsNone(run.get("walk_back"))

    def test_emptied_after_a_good_night(self):
        known = self.add(1)
        self.prove(known)
        before = self.last_good()
        self.emptied(self.ALL_NOTES)
        run = self.drilled()
        findings = [NO_NOTES, "Notes and comments: 13 in the last good backup, none now.",
                    "Attachments: 3 in the last good backup, none now."]
        self.assert_looks_wrong(run, findings)
        counts = [c["status"] for c in run["attempts"][0]["checks"] if c["id"] == "counts"]
        self.assertEqual(counts, ["pass"])                        # it matches its own manifest: 0 = 0
        self.assertEqual(self.last_good(), before)                # it never becomes the last proven one
        self.assertEqual(self.proven(run), known["backup_id"])
        self.assertEqual(web.public_view(run, self.now)["findings"], findings)

    def test_an_emptied_first_backup(self):
        self.emptied(self.ALL_NOTES)
        run = self.drilled()
        self.assert_looks_wrong(run, [NO_NOTES], " There is no older backup.")
        self.assertEqual((run["last_proven"], self.last_good()), (None, {}))

    def test_no_active_admin(self):
        self.emptied("UPDATE \"user\" SET row_status = 'ARCHIVED'")
        self.assert_looks_wrong(self.drilled(), [NO_ADMIN], " There is no older backup.")

    def assert_finds(self, good):
        run = self.drilled()
        self.assert_verdict(run, "looks_wrong", "looks_wrong")
        self.assertEqual((run["walk_back"]["result"], self.proven(run)), ("found", good["backup_id"]))
        self.assertTrue(run["headline"].endswith(f"The newest one that works is from {test_walk_back.day(good['backup_id'])}."),
                        run["headline"])
        self.assertEqual(ledger.last_good()["backup_id"], good["backup_id"])
        self.assertIn(NO_NOTES, run["findings"])                  # still tonight's

    def test_emptied_before_anything_was_proven(self):
        good, _ = self.add(1), self.emptied(self.ALL_NOTES)
        self.assert_finds(good)

    def test_emptied_and_the_last_proven_one_is_gone(self):
        good, _ = self.add(1), self.emptied(self.ALL_NOTES)
        at = self.taken - dt.timedelta(hours=6)
        self.prove({**self.manifest, "backup_id": settings.stamp(at), "taken_at": ledger.iso(at)})
        self.assert_finds(good)

    def test_tonights_is_not_compared_with_a_newer_one(self):
        # A later backup, with the first photos, was proven by hand and then deleted from Box.
        tonight, at = self.emptied("DELETE FROM attachment"), self.taken + dt.timedelta(hours=1)
        self.prove({**self.manifest, "backup_id": settings.stamp(at), "taken_at": ledger.iso(at)})
        run = self.drilled()
        self.assert_verdict(run, "recoverable", "ok")
        self.assertEqual((run["findings"], self.proven(run)), ([], tonight["backup_id"]))
        self.assertEqual(ledger.last_good()["backup_id"], tonight["backup_id"])

    def test_the_benchs_own_failure_says_nothing_about_the_notes(self):
        self.add(0)
        answer = {"state": "done", "timings": {}, "profile": None, "usual_check": {"list_exit": 0}, "arrived": {"memo": 0},
                  "checks": [{"id": "restores", "label": "", "status": "error", "detail": "the bench failed",
                              "expected": None, "actual": None}]}
        with mock.patch.object(night.bench_client, "attempt", return_value=answer):
            run = self.drilled()
        self.assert_verdict(run, "not_tested", "check_missing")
        self.assertIsNone(web.public_view(run, self.now)["notes_restored"])
        self.assertNotIn("came back", ledger.markdown(run))

    def test_only_the_photos_are_gone(self):
        self.prove(self.add(1))
        self.emptied("DELETE FROM attachment")
        self.assert_looks_wrong(self.drilled(), ["Attachments: 3 in the last good backup, none now."])

    def test_the_status_when_nothing_is_wrong(self):
        self.add(0)
        run = self.drilled()
        self.assertEqual((self.looks(run), run["findings"]), (["not_checked"], []))      # nothing to compare with yet
        self.add(-1 / 24)
        run = self.drilled()
        self.assertEqual((self.looks(run), run["findings"]), (["pass"], []))

    def test_walking_back_passes_over_an_emptied_one(self):
        known = self.add(2)
        self.prove(known)
        before = self.last_good()
        emptied, newest = self.emptied(self.ALL_NOTES, days=1), self.add(0, cut=True)
        run = self.drilled()
        self.assert_verdict(run, "broken", "restore_failed")
        self.assertEqual(self.tried(run), [m["backup_id"] for m in (newest, emptied, known)])
        self.assertEqual((self.proven(run), self.last_good()), (known["backup_id"], before))
        self.assertEqual(run["findings"], [])                     # the older one's findings are not tonight's

    def test_an_older_one_is_not_compared_with_a_newer_one(self):
        # From before the first photo. The last proven one, with photos, is gone from Box.
        taken = self.taken - dt.timedelta(hours=6)
        older, _ = self.emptied("DELETE FROM attachment", days=1), self.add(0, cut=True)
        self.prove({**self.manifest, "backup_id": settings.stamp(taken), "taken_at": ledger.iso(taken)})
        run = self.drilled()
        self.assertEqual((run["walk_back"]["result"], self.proven(run)), ("found", older["backup_id"]), self.lines)

    def test_facts_that_are_missing_are_no_pass(self):
        manifest = self.add(0)
        checks = [{"id": i, "label": i, "status": s, "detail": "", "expected": None, "actual": None} for i, s in
                  (("restores", "pass"), ("counts", "pass"), ("app_opens", "not_checked"), ("photo_files", "not_checked"),
                   ("photos_open", "not_checked"))]
        for facts in (None, {}, {"notes": 12}, {"active_admins": 1}, {"notes": None, "active_admins": 1},
                      {"notes": "12", "active_admins": True}):
            with self.subTest(facts):
                answer = {"state": "done", "checks": checks, "timings": {}, "usual_check": {"list_exit": 0},
                          "profile": {"tables": manifest["tables"], "facts": facts}}
                with mock.patch.object(night.bench_client, "attempt", return_value=answer):
                    self.assert_verdict(self.drilled(), "not_tested", "check_missing")
                self.assertEqual(self.last_good(), {})


class Record(unittest.TestCase):
    """ledger.last_good(): a record, none yet, or one that can't be read."""

    GOOD = {"format": 1, "backup_id": "2026-12-31T020003Z", "taken_at": "2026-12-31T02:00:03Z",
            "proven_at": "2026-12-31T05:00:41Z", "run_id": "2026-12-31T050002Z", "dump_sha256": "a" * 64,
            "files_sha256": "b" * 64, **copy(), "photos": "not_checked"}

    def setUp(self):
        self.box = helpers.SmallBox(self)
        helpers.use(self, {"RD_BASE": helpers.workdir(self), "RD_BOX_PATIENCE_S": "0.2", "RD_BOX_FIRST_WAIT_S": "0.01",
                           "RD_BOX_LONGEST_WAIT_S": "0.05"})

    def put(self, name, record=None):
        root = self.box.folder_named("restore-drill") or self.box.add_folder("restore-drill", "0")
        folder = self.box.folder_named("restore-drill", "last-good") or self.box.add_folder("last-good", root)
        if name:
            self.box.add_file(name, folder, record if isinstance(record, bytes) else json.dumps(record).encode())

    def test_none_yet(self):
        self.assertIsNone(ledger.last_good())
        self.assertEqual(len(self.box.folders), 1)                # asking never makes a folder
        self.put(None)
        self.assertIsNone(ledger.last_good())
        self.put("notes.txt", b"not ours")
        self.assertIsNone(ledger.last_good())

    def test_a_record(self):
        self.put("2026-12-31T050002Z.json", self.GOOD)
        self.assertEqual(ledger.last_good(), self.GOOD)

    def test_the_newest_name_wins(self):
        for n, name in enumerate(("2026-12-31T050002Z-10", "2026-12-30T050002Z", "2026-12-31T050002Z-2",
                                  "2026-12-31T050002Z")):
            self.put(name + ".json", {**self.GOOD, "photos": str(n)})
        self.assertEqual(ledger.last_good()["photos"], "0")

    def test_unreadable_is_never_none(self):
        odd = [b"", b"{", b"[]", b"null", b"\xff\xfe"]
        odd += [{k: v for k, v in self.GOOD.items() if k != gone}
                for gone in ("format", "backup_id", "taken_at", "dump_sha256", "files_sha256", "tables", "facts")]
        odd += [{**self.GOOD, **change} for change in (
            {"format": 2}, {"backup_id": "yesterday"}, {"backup_id": None}, {"taken_at": "2026-12-31"}, {"taken_at": 5},
            {"taken_at": "2026-13-31T02:00:03Z"}, {"dump_sha256": "x"}, {"files_sha256": None}, {"tables": {}},
            {"tables": {"memo": 5}}, {"tables": {"memo": {"rows": "13"}}}, {"facts": None})]
        self.put("2026-12-30T050002Z.json", self.GOOD)            # an older, good one doesn't hide it
        for record in odd:
            with self.subTest(record):
                self.put("2026-12-31T050002Z.json", record)
                with self.assertRaises(ledger.LastGoodUnreadable):
                    ledger.last_good()
                for i in [i for i, f in self.box.files.items() if f["name"] == "2026-12-31T050002Z.json"]:
                    del self.box.files[i]

    def test_damaged_on_the_way_twice(self):
        self.put("2026-12-31T050002Z.json", self.GOOD)
        self.box.damage = 1
        self.assertEqual(ledger.last_good(), self.GOOD)
        self.box.damage = 2
        with self.assertRaises(ledger.LastGoodUnreadable):
            ledger.last_good()

    def test_box_down_is_box_down(self):
        self.put("2026-12-31T050002Z.json", self.GOOD)
        self.box.outage = lambda: 500
        with self.assertRaises(box.BoxUnavailable):
            ledger.last_good()
        self.box.outage = lambda: 401
        with self.assertRaises(box.BoxSignin):
            ledger.last_good()


class RecordRecipe(unittest.TestCase):
    """Slice 4: a record's recipe is what Restore and the bench will run, so one that isn't allowed is unreadable."""

    setUp, put = Record.setUp, Record.put

    def test_allowed(self):
        for recipe in (helpers.DEFAULT_RECIPE, {**helpers.DEFAULT_RECIPE, "origin": "person"}):
            self.put("2026-12-31T050002Z.json", {**Record.GOOD, "recipe": recipe})
            self.assertEqual(ledger.last_good()["recipe"], recipe)
            for i in list(self.box.files):
                del self.box.files[i]

    def test_refused_is_unreadable(self):
        for recipe in (None, "default", {**helpers.DEFAULT_RECIPE, "steps": [{"type": "shell"}]},
                       {**helpers.DEFAULT_RECIPE, "steps": [{"type": "unpack_files"}, {"type": "restore_db"}]}):
            with self.subTest(recipe):
                self.put("2026-12-31T050002Z.json", {**Record.GOOD, "recipe": recipe})
                with self.assertRaises(ledger.LastGoodUnreadable):
                    ledger.last_good()
                for i in list(self.box.files):
                    del self.box.files[i]


class RecordInADrill(test_walk_back.Nights):
    def test_unreadable(self):
        self.prove(self.add(0))
        [record] = [f for f in self.box.files.values() if f["name"] == "2026-12-01T050002Z.json"]
        record.update(data=b"{", sha1="60ba4b2daa4ed4d070fec06687e249e0e6f9ee45")      # Box holds just that
        before = self.last_good()
        run = self.drilled()
        self.assert_verdict(run, "not_tested", "last_proven_unreadable")
        self.assertEqual((self.code, run["attempts"], self.last_good()), (1, [], before))
        self.assertEqual(run["headline"], "Not tested. The record of the last good backup could not be read.")
        self.assertEqual(web.public_view(run, self.now)["loss_text"],
                         "The record of the last good backup could not be read.")

    def test_box_fails_before_the_record(self):
        # We don't know what the record says, so the page never claims that nothing has been proven.
        self.prove(self.add(0))
        real = night.box.backups
        for status, reason in ((500, "box_unavailable"), (401, "box_signin")):
            with self.subTest(status):
                shutil.rmtree(os.path.join(settings.BASE, "runs"), ignore_errors=True)
                self.box.outage = lambda: None

                def backups():
                    found = real()
                    self.box.outage = lambda: status              # down between the list and the record
                    return found
                with mock.patch.object(night.box, "backups", backups):
                    run = self.drilled()
                self.assert_verdict(run, "not_tested", reason)
                self.assertNotIn("No backup has been proven", web.public_view(run, self.now)["loss_text"])

    def test_box_down_from_the_start(self):
        self.prove(self.add(0))
        self.box.outage = lambda: 500
        run = self.drilled()
        self.assert_verdict(run, "not_tested", "box_unavailable")
        self.assertNotIn("No backup has been proven", web.public_view(run, self.now)["loss_text"])


if __name__ == "__main__":
    unittest.main()
