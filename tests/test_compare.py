"""Slice 3: an emptied app is caught, and the record of the last proven backup is never guessed at.
Slice 6: a backup that restores but doesn't look like the last proven one is caught too, and ops.demo blank_notes
plants one."""
import copy as copies
import datetime as dt
import io
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import unittest
from contextlib import redirect_stdout
from unittest import mock

from agent import ledger, night, verdict, web
from app import backup
from common import box, pg, settings
from ops import demo
from tests import helpers, test_walk_back, test_web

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


class LooksWrong(test_walk_back.Nights):
    """Shared by the drills of slices 3 and 6. No tests of its own, so none runs twice."""

    def emptied(self, sql, days=0):
        """A backup of the notes app after SQL went over it, as it would be made that night."""
        db, _ = helpers.memos_db(self)
        helpers.sql(sql, db)
        work = helpers.workdir(self)
        manifest = backup.make(work, db)
        helpers.sql(f"DROP DATABASE {db} WITH (FORCE)")
        return self.add(days, source=(work, manifest))

    def looks(self, run):
        return [c["status"] for c in run["attempts"][-1]["checks"] if c["id"] == "looks_like_last_proven"]

    def assert_looks_wrong(self, run, findings, walked=""):
        self.assert_verdict(run, "looks_wrong", "looks_wrong")
        self.assertEqual((run["findings"], self.looks(run), self.code), (findings, ["fail"], 0))
        self.assertEqual(run["headline"], "Restores, but looks wrong. It does not look like the last good backup." + walked)
        self.assertEqual(len(run["attempts"]), 1)
        if not walked:                                            # Restore already has the last proven one: no walk back
            self.assertIsNone(run.get("walk_back"))


class EmptiedNight(LooksWrong):
    ALL_NOTES = "TRUNCATE memo, attachment, memo_relation, memo_share, reaction RESTART IDENTITY CASCADE"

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
            self.box.files.clear()

    def test_refused_is_unreadable(self):
        for recipe in (None, "default", {**helpers.DEFAULT_RECIPE, "steps": [{"type": "shell"}]},
                       {**helpers.DEFAULT_RECIPE, "steps": [{"type": "unpack_files"}, {"type": "restore_db"}]}):
            with self.subTest(recipe):
                self.put("2026-12-31T050002Z.json", {**Record.GOOD, "recipe": recipe})
                with self.assertRaises(ledger.LastGoodUnreadable):
                    ledger.last_good()
                self.box.files.clear()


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


# Slice 6: it restores, but it looks wrong.

MEMO = {"id": "integer", "uid": "text", "creator_id": "integer", "created_ts": "bigint", "updated_ts": "bigint",
        "row_status": "text", "content": "text", "visibility": "text", "pinned": "boolean", "payload": "jsonb",
        "space_id": "integer"}
ATTACHMENT = {"id": "integer", "uid": "text", "creator_id": "integer", "created_ts": "bigint", "updated_ts": "bigint",
              "filename": "text", "blob": "bytea", "type": "text", "size": "integer", "memo_id": "integer",
              "storage_type": "text", "reference": "text", "payload": "text"}
USER = {"id": "integer", "created_ts": "bigint", "updated_ts": "bigint", "row_status": "text", "username": "text",
        "role": "text", "email": "text", "nickname": "text", "password_hash": "text", "avatar_url": "text",
        "description": "text"}
SPACE = {"id": "integer", "uid": "text", "title": "text", "description": "text", "payload": "jsonb"}
REACTION = {"id": "integer", "created_ts": "bigint", "creator_id": "integer", "memo_id": "integer",
            "reaction_type": "text"}
USER_SETTING = {"user_id": "integer", "key": "text", "value": "text"}
MEMO_SHARE = {"id": "integer", "uid": "text", "memo_id": "integer", "creator_id": "integer", "created_ts": "bigint",
              "expires_ts": "bigint"}
SKIPPED = ("memo.space_id", "attachment.blob", "attachment.memo_id", "attachment.reference", "user.email",
           "user.nickname", "user.avatar_url", "user.description", "space.description", "space.payload",
           "memo.content")


def app(memo=240, attachment=20, user=1, space=0, reaction=3, user_setting=2, notes=None, empty_notes=0, admins=1):
    """A last good backup or a restored copy, as pg.profile and pg.facts give them. The columns Memos leaves
    blank (measured on the real backups) are blank in every row."""
    def table(rows, columns, blank=()):
        return {"rows": rows, "columns": {c: {"type": t, "blank": rows if c in blank else 0} for c, t in columns.items()}}
    return {"tables": {"memo": table(memo, MEMO, ("space_id",)), "attachment": table(attachment, ATTACHMENT, ("blob",)),
                       "user": table(user, USER, ("email", "avatar_url", "description")), "space": table(space, SPACE),
                       "reaction": table(reaction, REACTION), "user_setting": table(user_setting, USER_SETTING),
                       "memo_share": table(0, MEMO_SHARE)},
            "facts": {"notes": memo if notes is None else notes, "photos": attachment, "empty_notes": empty_notes,
                      "active_admins": admins, "newest_note_at": "2026-12-31T23:10:00Z"}}


def blanks(side, column, n):
    """SIDE with N blank values in COLUMN (table.column)."""
    table, name = column.split(".")
    side["tables"][table]["columns"][name]["blank"] = n
    return side


class Compare(unittest.TestCase):
    def compared(self, old, new):
        """compare(OLD, NEW); every sentence it makes is one that finding() accepts."""
        said = verdict.compare(old, new)
        for sentence in said:
            self.assertTrue(verdict.finding(sentence), sentence)
        return said


class Ordinary(Compare):
    def test_the_same_copy(self):
        self.assertEqual(self.compared(app(), app()), [])

    def test_new_notes_and_attachments_under_the_limits(self):
        self.assertEqual(self.compared(app(), app(memo=260, attachment=40)), [])
        self.assertEqual(self.compared(app(), app(memo=237, attachment=17)), [])

    def test_a_reaction_gone_and_new_sign_ins(self):
        self.assertEqual(self.compared(app(), app(reaction=2, user_setting=9)), [])

    def test_without_a_last_good_backup(self):
        self.assertEqual(self.compared(None, app()), [])
        self.assertEqual(self.compared(None, app(notes=0)), [NO_NOTES])         # only what emptied() says
        self.assertEqual(self.compared(None, app(memo=1, empty_notes=200, space=90)), [])

    def test_columns_that_are_normally_blank(self):
        for column in SKIPPED:                                   # from none blank to all, in a table with enough rows
            with self.subTest(column):
                old, new = blanks(app(user=30, space=30), column, 0), app(user=30, space=30)
                rows = new["tables"][column.split(".")[0]]["rows"]
                self.assertEqual(self.compared(old, blanks(new, column, rows)), [])


class Rows(Compare):
    def test_a_fall_of_more_than_3_rows(self):
        self.assertEqual(self.compared(app(), app(attachment=17)), [])
        self.assertEqual(self.compared(app(), app(attachment=16)),
                         ["Attachments: 20 in the last good backup, 16 now."])

    def test_a_fall_of_more_than_10_percent(self):
        self.assertEqual(self.compared(app(), app(memo=216)), [])
        self.assertEqual(self.compared(app(), app(memo=215)),
                         ["Notes and comments: 240 in the last good backup, 215 now."])

    def test_growth_of_more_than_20_rows(self):
        self.assertEqual(self.compared(app(), app(attachment=40)), [])
        self.assertEqual(self.compared(app(), app(attachment=41)),
                         ["Attachments: 20 in the last good backup, 41 now."])

    def test_growth_of_more_than_50_percent(self):
        self.assertEqual(self.compared(app(), app(memo=360)), [])
        self.assertEqual(self.compared(app(), app(memo=361)),
                         ["Notes and comments: 240 in the last good backup, 361 now."])

    def test_half_the_notes_gone(self):
        self.assertEqual(self.compared(app(), app(memo=120)),
                         ["Notes and comments: 240 in the last good backup, 120 now."])

    def test_many_more_notes(self):
        self.assertEqual(self.compared(app(), app(memo=5000)),
                         ["Notes and comments: 240 in the last good backup, 5000 now."])

    def test_growth_from_0(self):
        self.assertEqual(self.compared(app(), app(space=20)), [])
        self.assertEqual(self.compared(app(), app(space=21)), ["Spaces: 0 in the last good backup, 21 now."])

    def test_all_four_tables(self):
        self.assertEqual(self.compared(app(space=30), app(memo=100, attachment=5, user=30, space=3)),
                         ["Attachments: 20 in the last good backup, 5 now.",
                          "Notes and comments: 240 in the last good backup, 100 now.",
                          "Spaces: 30 in the last good backup, 3 now.",
                          "Accounts: 1 in the last good backup, 30 now."])

    def test_other_tables_change_freely(self):
        self.assertEqual(self.compared(app(reaction=500), app(reaction=0, user_setting=4000)), [])

    def test_a_table_gone_to_0_is_said_once(self):
        self.assertEqual(self.compared(app(), app(attachment=0)), ["Attachments: 20 in the last good backup, none now."])
        self.assertEqual(self.compared(app(space=30), app(space=0)), ["Spaces: 30 in the last good backup, 0 now."])


class Blank(Compare):
    def test_a_rise_of_more_than_5_points(self):
        self.assertEqual(self.compared(app(), blanks(app(), "memo.payload", 12)), [])          # 5 points exactly
        self.assertEqual(self.compared(app(), blanks(app(), "memo.payload", 13)),
                         ["Blank values in memo.payload: 0% before, 5% now."])

    def test_at_least_5_rows(self):
        self.assertEqual(self.compared(app(), blanks(app(), "attachment.filename", 4)), [])     # 20 points
        self.assertEqual(self.compared(app(), blanks(app(), "attachment.filename", 5)),
                         ["Blank values in attachment.filename: 0% before, 25% now."])
        self.assertEqual(self.compared(app(), blanks(app(), "attachment.filename", 10)),
                         ["Blank values in attachment.filename: 0% before, 50% now."])

    def test_old_blanks_that_stay(self):
        old = blanks(app(), "attachment.filename", 10)
        self.assertEqual(self.compared(old, blanks(app(), "attachment.filename", 10)), [])
        self.assertEqual(self.compared(old, blanks(app(), "attachment.filename", 14)), [])
        self.assertEqual(self.compared(old, blanks(app(), "attachment.filename", 15)),
                         ["Blank values in attachment.filename: 50% before, 75% now."])

    def test_an_empty_table_before_or_now(self):
        self.assertEqual(self.compared(app(), blanks(app(space=10), "space.title", 10)),
                         ["Blank values in space.title: 0% before, 100% now."])
        self.assertEqual(self.compared(blanks(app(), "attachment.filename", 20), app(attachment=0)),
                         ["Attachments: 20 in the last good backup, none now."])

    def test_only_the_four_tables(self):
        self.assertEqual(self.compared(app(reaction=10), blanks(app(reaction=10), "reaction.reaction_type", 10)), [])
        self.assertEqual(self.compared(app(user_setting=9), blanks(app(user_setting=9), "user_setting.value", 9)), [])


class NoteText(Compare):
    def test_a_rise_of_more_than_5_notes(self):
        self.assertEqual(self.compared(app(memo=40), app(memo=40, empty_notes=5)), [])
        self.assertEqual(self.compared(app(memo=40), app(memo=40, empty_notes=6)),
                         ["Note text: 0% blank before, 15% now."])

    def test_a_rise_of_more_than_5_percent_of_the_notes(self):
        self.assertEqual(self.compared(app(), app(empty_notes=12)), [])
        self.assertEqual(self.compared(app(), app(empty_notes=13)), ["Note text: 0% blank before, 5% now."])

    def test_the_percentages(self):
        self.assertEqual(self.compared(app(), app(empty_notes=221)), ["Note text: 0% blank before, 92% now."])

    def test_5_percent_of_the_notes_there_are_now(self):
        self.assertEqual(self.compared(app(), app(memo=100, empty_notes=6)),
                         ["Note text: 0% blank before, 6% now.",
                          "Notes and comments: 240 in the last good backup, 100 now."])
        self.assertEqual(self.compared(app(memo=100), app(empty_notes=6)),
                         ["Notes and comments: 100 in the last good backup, 240 now."])

    def test_notes_that_were_blank_before(self):
        old = app(empty_notes=10)
        self.assertEqual(self.compared(old, app(empty_notes=15)), [])
        self.assertEqual(self.compared(old, app(empty_notes=22)), [])
        self.assertEqual(self.compared(old, app(empty_notes=23)), ["Note text: 4% blank before, 10% now."])
        self.assertEqual(self.compared(old, app(empty_notes=40)), ["Note text: 4% blank before, 17% now."])

    def test_a_steady_share_in_a_growing_app(self):
        self.assertEqual(self.compared(app(notes=100, empty_notes=10), app(notes=200, empty_notes=21)), [])

    def test_the_count_limit_from_both_sides(self):
        old = app(notes=100, empty_notes=10)
        self.assertEqual(self.compared(old, app(notes=50, empty_notes=15)), [])           # 5 more, 20 points
        self.assertEqual(self.compared(old, app(notes=50, empty_notes=16)), ["Note text: 10% blank before, 32% now."])

    def test_the_share_limit_from_both_sides(self):
        old = app(notes=100, empty_notes=10)
        self.assertEqual(self.compared(old, app(notes=200, empty_notes=30)), [])           # 20 more, exactly 5 points
        self.assertEqual(self.compared(old, app(notes=200, empty_notes=31)), ["Note text: 10% blank before, 16% now."])

    def test_a_real_rise_on_top_of_a_baseline(self):
        self.assertEqual(self.compared(app(notes=100, empty_notes=10), app(notes=200, empty_notes=40)),
                         ["Note text: 10% blank before, 20% now."])


class Structure(Compare):
    def without(self, side, table, column=None):
        if column:
            del side["tables"][table]["columns"][column]
        else:
            del side["tables"][table]
        return side

    def typed(self, side, column, kind):
        table, name = column.split(".")
        side["tables"][table]["columns"][name]["type"] = kind
        return side

    def test_a_missing_table(self):
        self.assertEqual(self.compared(app(), self.without(app(), "memo_share")), ["Table memo_share is missing."])
        self.assertEqual(self.compared(app(space=30), self.without(app(space=30), "space")), ["Table space is missing."])
        self.assertEqual(self.compared(app(), self.without(app(), "attachment")),
                         ["Attachments: 20 in the last good backup, none now.", "Table attachment is missing."])

    def test_a_missing_column(self):
        self.assertEqual(self.compared(app(), self.without(app(), "memo", "pinned")), ["Column memo.pinned is missing."])
        self.assertEqual(self.compared(app(), self.without(app(), "reaction", "reaction_type")),
                         ["Column reaction.reaction_type is missing."])

    def test_another_type(self):
        self.assertEqual(self.compared(app(), self.typed(app(), "memo.pinned", "text")),
                         ["Column memo.pinned has another type."])
        self.assertEqual(self.compared(app(), self.typed(app(), "user_setting.value", "jsonb")),
                         ["Column user_setting.value has another type."])
        new = blanks(self.typed(app(), "attachment.filename", "character varying"), "attachment.filename", 20)
        self.assertEqual(self.compared(app(), new), ["Column attachment.filename has another type."])

    def test_a_stray_table_and_column_are_never_named(self):
        new = app()
        new["tables"]["heliotrope_ledger"] = {"rows": 5, "columns": {"x": {"type": "text", "blank": 0}}}
        new["tables"]["memo"]["columns"]["heliotrope-ledger"] = {"type": "text", "blank": 0}
        said = self.compared(app(), new)
        self.assertEqual(said, ["New tables: 1.", "New columns in memo: 1."])
        self.assertNotIn("heliotrope", " ".join(said))

    def test_odd_names_from_the_last_good_backup(self):
        old, new = app(), app()
        for name in ("Odd Name", "x" * 64, "memo<b>", "9lives"):
            old["tables"][name] = {"rows": 0, "columns": {}}
        old["tables"]["memo"]["columns"]["Köln"] = {"type": "text", "blank": 0}
        old["tables"]["ok_" + "x" * 60] = {"rows": 0, "columns": {}}
        self.assertEqual(self.compared(old, new), ["Table (another name) is missing."] * 3      # 9lives, Odd Name, memo<b>
                         + ["Table ok_" + "x" * 60 + " is missing.", "Table (another name) is missing.",
                            "Column memo.(another name) is missing."])

    def test_several_at_once_in_the_fixed_order(self):
        new = app(memo=120, attachment=0, notes=120, empty_notes=60)
        blanks(new, "memo.payload", 120)
        del new["tables"]["memo_share"], new["tables"]["memo"]["columns"]["pinned"]
        self.typed(new, "reaction.reaction_type", "integer")
        new["tables"]["stray"] = {"rows": 0, "columns": {}}
        new["tables"]["user"]["columns"]["stray"] = {"type": "text", "blank": 0}
        self.assertEqual(self.compared(app(), new),
                         ["Attachments: 20 in the last good backup, none now.",
                          "Note text: 0% blank before, 50% now.",
                          "Notes and comments: 240 in the last good backup, 120 now.",
                          "Blank values in memo.payload: 0% before, 100% now.",
                          "Table memo_share is missing.",
                          "New tables: 1.",
                          "Column memo.pinned is missing.",
                          "Column reaction.reaction_type has another type.",
                          "New columns in user: 1."])

    def test_a_fresh_database(self):
        fresh = app(memo=0, attachment=0, user=0, space=0, reaction=0, user_setting=0, admins=0)
        self.assertEqual(self.compared(app(), fresh),
                         [NO_NOTES, NO_ADMIN, "Notes and comments: 240 in the last good backup, none now.",
                          "Attachments: 20 in the last good backup, none now.",
                          "Accounts: 1 in the last good backup, none now."])


class Sentences(unittest.TestCase):
    GOOD = ["Note text: 0% blank before, 92% now.", "Notes and comments: 240 in the last good backup, 120 now.",
            "Spaces: 0 in the last good backup, 21 now.", "Blank values in attachment.filename: 0% before, 50% now.",
            "Table memo_share is missing.", "Table (another name) is missing.", "Column memo.pinned is missing.",
            "Column memo.(another name) is missing.", "Column memo.pinned has another type.", "New tables: 1.",
            "New columns in memo: 12.", NO_NOTES, "Attachments: 3 in the last good backup, none now."]
    NEAR = ["Note text: 0% blank before, 92% now. ", "Note text: 0% blank before, 92% now.\n",
            "Note text: 0% blank before, 92% now. Call us.", "Note text: 0% blank before, 101% now.",
            "Note text: 0% blank before, 92 now.", "Pets: 3 in the last good backup, 1 now.",
            "Notes and comments: 240 in the last good backup, 120 now, heliotrope-ledger.",
            "Blank values in attachment.file name: 0% before, 50% now.",
            "Blank values in reaction.reaction_type: 0% before, 50% now.",
            "Table <b>memo</b> is missing.", "Table heliotrope-ledger is missing.", "Table memo share is missing.",
            "Column memo.heliotrope-ledger is missing.", "Column memo is missing.", "Column memo.pinned is missing",
            "New tables: heliotrope-ledger.", "New tables: 0.", "New columns in memo: 1.\nNew tables: 1.",
            "heliotrope-ledger", "", None, 5]

    def test_the_sentences(self):
        for text in self.GOOD:
            self.assertTrue(verdict.finding(text), text)
        for text in self.NEAR:
            self.assertFalse(verdict.finding(text), text)

    def test_on_the_page_and_in_the_report(self):
        run = test_web.record(verdict="looks_wrong", reason="looks_wrong", findings=self.GOOD + self.NEAR)
        self.assertEqual(web.public_view(run, test_web.NOW)["findings"], self.GOOD)
        report = ledger.markdown(run)
        for text in self.GOOD:
            self.assertIn(f"- {text}\n", report + "\n")
        self.assertNotIn("heliotrope", report)
        self.assertNotIn("Pets", report)


class Limits(unittest.TestCase):
    NAMES = ("FALL_ROWS", "FALL_PERCENT", "GROW_ROWS", "GROW_PERCENT", "BLANK_ROWS", "BLANK_POINTS", "EMPTY_NOTES",
             "EMPTY_NOTES_PERCENT")

    def test_changed_with_rd(self):
        env = {**os.environ, **{f"RD_{name}": str(n + 30) for n, name in enumerate(self.NAMES)}}
        done = subprocess.run([sys.executable, "-c", "from common import settings as s; print(" + ", ".join(
            f"s.{name}" for name in self.NAMES) + ")"], env=env, cwd=helpers.ROOT, capture_output=True, text=True)
        self.assertEqual(done.stdout, "30 31 32 33 34 35 36 37\n", done.stderr)
        self.assertEqual(verdict.compare(app(), app(attachment=16)), ["Attachments: 20 in the last good backup, 16 now."])
        helpers.use(self, {"RD_FALL_ROWS": "4"})
        self.assertEqual(verdict.compare(app(), app(attachment=16)), [])


class LooksWrongNight(LooksWrong):
    BLANK = "UPDATE memo SET content = ''"
    NOTE_TEXT = "Note text: 0% blank before, 75% now."          # 9 of the 12 notes have no photo

    def test_blank_notes_after_a_good_night(self):
        known = self.add(1)
        self.prove(known)
        before = self.last_good()
        self.emptied(self.BLANK)
        run = self.drilled()
        self.assert_looks_wrong(run, [self.NOTE_TEXT])
        self.assertEqual([c["status"] for c in run["attempts"][0]["checks"] if c["id"] == "counts"], ["pass"])
        self.assertEqual(self.last_good(), before)
        self.assertEqual(self.proven(run), known["backup_id"])
        self.assertEqual(web.public_view(run, self.now)["findings"], [self.NOTE_TEXT])
        [detail] = [c["detail"] for c in run["attempts"][0]["checks"] if c["id"] == "looks_like_last_proven"]
        self.assertEqual(detail, self.NOTE_TEXT)                  # what the model is told as the error
        self.assertNotIn(helpers.SECRET_WORD, json.dumps(run) + "\n".join(self.lines))

    def test_a_stray_table_and_a_dropped_column_then_an_ordinary_night(self):
        known = self.add(1)
        self.prove(known)
        db, _ = helpers.memos_db(self)
        helpers.sql("CREATE TABLE heliotrope_ledger (x int); ALTER TABLE memo DROP COLUMN pinned", db, user="memos")
        work = helpers.workdir(self)
        manifest = backup.make(work, db)
        helpers.sql(f"DROP DATABASE {db} WITH (FORCE)")
        self.add(0, source=(work, manifest))
        run = self.drilled()
        self.assert_looks_wrong(run, ["New tables: 1.", "Column memo.pinned is missing."])
        self.assertEqual(self.proven(run), known["backup_id"])
        ordinary = self.add(-1 / 24)
        run = self.drilled()
        self.assert_verdict(run, "recoverable", "ok")
        self.assertEqual((run["findings"], self.looks(run)), ([], ["pass"]))
        self.assertEqual(ledger.last_good()["backup_id"], ordinary["backup_id"])

    def test_blank_notes_and_the_last_proven_one_is_gone(self):
        good, _ = self.add(1), self.emptied(self.BLANK)
        at = self.taken - dt.timedelta(hours=6)
        self.prove({**self.manifest, "backup_id": settings.stamp(at), "taken_at": ledger.iso(at)})
        run = self.drilled()
        self.assert_verdict(run, "looks_wrong", "looks_wrong")
        self.assertEqual((run["walk_back"]["result"], self.proven(run)), ("found", good["backup_id"]))
        self.assertEqual(ledger.last_good()["backup_id"], good["backup_id"])
        self.assertEqual(run["findings"], [self.NOTE_TEXT])

    CHECKS = [{"id": i, "label": i, "status": s, "detail": "", "expected": None, "actual": None} for i, s in
              (("restores", "pass"), ("counts", "pass"), ("app_opens", "not_checked"), ("photo_files", "not_checked"),
               ("photos_open", "not_checked"))]

    def odd(self, side, change):
        """A deep copy of SIDE (tables and facts) with CHANGE(copy) applied."""
        side = copies.deepcopy({"tables": side["tables"], "facts": side["facts"]})
        change(side)
        return side

    def assert_not_compared(self, run, before):
        self.assert_verdict(run, "not_tested", "check_missing")
        self.assertEqual(self.looks(run), ["error"])
        self.assertEqual(self.last_good(), before)

    def test_what_cannot_be_compared_in_the_restored_copy(self):
        manifest = self.add(0)
        self.prove(self.add(1))
        before = self.last_good()
        tables = lambda s: s["tables"]                                         # noqa: E731
        changes = [lambda s: s["facts"].pop("empty_notes"), lambda s: s["facts"].update(empty_notes="0"),
                   lambda s: s["facts"].update(empty_notes=True), lambda s: s["facts"].update(empty_notes=-1),
                   lambda s: s["facts"].update(empty_notes=99), lambda s: tables(s)["memo"].pop("rows"),
                   lambda s: tables(s)["memo"].update(rows="13"), lambda s: tables(s)["reaction"].pop("columns"),
                   lambda s: tables(s)["reaction"].update(columns=[]),
                   lambda s: tables(s)["memo"]["columns"]["pinned"].pop("type"),
                   lambda s: tables(s)["memo"]["columns"]["pinned"].update(type=5),
                   lambda s: tables(s)["memo"]["columns"]["pinned"].pop("blank"),
                   lambda s: tables(s)["memo"]["columns"]["pinned"].update(blank=None),
                   lambda s: tables(s)["memo"]["columns"]["pinned"].update(blank=True),
                   lambda s: tables(s)["memo"]["columns"]["pinned"].update(blank=99),
                   lambda s: tables(s)["memo"]["columns"].update(pinned="boolean"),
                   lambda s: tables(s).update(memo=[])]
        for n, change in enumerate(changes):
            with self.subTest(n):
                answer = {"state": "done", "checks": self.CHECKS, "timings": {}, "usual_check": {"list_exit": 0},
                          "profile": self.odd(manifest, change)}
                with mock.patch.object(night.bench_client, "attempt", return_value=answer):
                    self.assert_not_compared(self.drilled(), before)

    def test_what_cannot_be_compared_in_the_last_good_record(self):
        self.add(0)
        known = self.add(1)
        changes = [lambda s: s["facts"].pop("empty_notes"), lambda s: s["facts"].update(notes=12.0),
                   lambda s: s["tables"]["memo"].pop("columns"),
                   lambda s: s["tables"]["memo"]["columns"]["pinned"].pop("blank"),
                   lambda s: s["tables"]["memo"]["columns"]["pinned"].update(blank="0"),
                   lambda s: s["tables"]["memo"]["columns"]["pinned"].pop("type")]
        for n, change in enumerate(changes):
            with self.subTest(n):
                self.prove({**known, **self.odd(known, change)}, run_id=f"2026-12-{n + 10}T050002Z")
                before = self.last_good()
                self.assert_not_compared(self.drilled(), before)


class BlankNotes(unittest.TestCase):
    """ops.demo blank_notes: a real backup of a scratch copy whose note text is blank. The live app is only read."""

    setUp, uploaded = test_walk_back.CutOff.setUp, test_walk_back.CutOff.uploaded

    def blank_notes(self):
        with redirect_stdout(io.StringIO()) as out:
            code = demo.main(["blank_notes"])
        self.said = out.getvalue()
        self.assertNotIn(helpers.SECRET_WORD, self.said)
        self.assertNotRegex(self.said, r"note \d|a comment")          # no note text is ever printed
        self.assertEqual(helpers.sql("SELECT datname FROM pg_database ORDER BY 1"), self.databases)   # nothing left
        return code

    def test_a_backup_with_blank_notes(self):
        self.assertEqual(self.blank_notes(), 0, self.said)
        names = [name for name, _ in self.uploaded()]
        self.assertEqual(names, ["memos.dump", "files.tar.gz", "PLANTED.txt", "manifest.json"])
        files = dict(self.uploaded())
        manifest = json.loads(files["manifest.json"])
        self.assertEqual((manifest["facts"]["notes"], manifest["facts"]["empty_notes"]), (12, 9))
        self.assertEqual(manifest["tables"]["memo"]["rows"], 13)
        self.assertIn(b"on purpose", files["PLANTED.txt"])
        self.assertIn("(planted)", self.said)
        dump = os.path.join(helpers.workdir(self), "memos.dump")
        with open(dump, "wb") as f:
            f.write(files["memos.dump"])
        self.assertEqual((manifest["dump"]["bytes"], manifest["dump"]["sha256"]), (os.path.getsize(dump), pg.sha256(dump)))
        scratch = helpers.fresh_db(self)
        helpers.restore(scratch, dump)
        self.assertEqual(helpers.sql("SELECT count(*), count(*) FILTER (WHERE content <> '') FROM memo", scratch),
                         "13|0\n")
        self.assertEqual(helpers.sql("SELECT count(*) FILTER (WHERE content <> '') FROM memo", self.db), "13\n")
        self.assertEqual(helpers.sql(f"SELECT count(*) FROM memo WHERE content LIKE '%{helpers.SECRET_WORD}%'", self.db),
                         "1\n")                                   # the live notes are as they were

    def test_a_leftover_scratch_database(self):
        helpers.sql("CREATE DATABASE memos_blank OWNER memos")
        helpers.sql("CREATE TABLE left_over (x int)", "memos_blank")
        self.assertEqual(self.blank_notes(), 0, self.said)
        self.assertEqual(len(self.uploaded()), 4)

    def test_no_live_database(self):
        helpers.use(self, {"RD_MEMOS_DB": "rd_not_there"})
        self.assertEqual(self.blank_notes(), 1)
        self.assertIn("STOP: ", self.said)
        self.assertEqual(self.uploaded(), [])

    def test_box_down(self):
        self.box.outage = lambda: 500
        self.assertEqual(self.blank_notes(), 1)
        self.assertIn("STOP: ", self.said)

    def test_it_waits_for_the_lock(self):
        held, code = backup.lock(), []
        try:
            thread = threading.Thread(target=lambda: code.append(demo.main(["blank_notes"])), daemon=True)
            with redirect_stdout(io.StringIO()):
                thread.start()
                time.sleep(1)
                self.assertTrue(thread.is_alive())
                self.assertEqual(self.uploaded(), [])
                held.close()
                thread.join(60)
        finally:
            held.close()
        self.assertEqual(code, [0])
        self.assertEqual(len(self.uploaded()), 4)
        self.assertEqual(helpers.sql("SELECT datname FROM pg_database ORDER BY 1"), self.databases)


class BlankNotesStory(test_walk_back.Nights):
    """The live check of slice 6, on the small Box and the local bench."""

    def test_planted_caught_and_quiet_again(self):
        good = self.add(1)
        self.prove(good)
        db, data = helpers.memos_db(self)
        helpers.use(self, {"RD_MEMOS_DB": db, "RD_MEMOS_DATA": data,
                           "RD_APP_LOCK": os.path.join(helpers.workdir(self), "app.lock")})
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(demo.main(["blank_notes"]), 0, out.getvalue())
        helpers.sql(f"DROP DATABASE {db} WITH (FORCE)")
        run = self.drilled()
        self.assert_verdict(run, "looks_wrong", "looks_wrong")
        view = web.public_view(run, self.now)
        self.assertEqual((view["headline"], view["findings"], view["planted"], view["last_proven_at"]),
                         ("Restores, but looks wrong. It does not look like the last good backup.",
                          [LooksWrongNight.NOTE_TEXT], True, good["taken_at"]))
        self.assertIsNone(run.get("walk_back"))

        self.add(-1 / 24)                                         # an hour later, a normal backup
        run = self.drilled()
        self.assert_verdict(run, "recoverable", "ok")
        view = web.public_view(run, self.now)
        self.assertEqual((view["findings"], view["planted"]), ([], False))
        self.assertEqual(ledger.last_good()["backup_id"], run["backup_id"])


if __name__ == "__main__":
    unittest.main()
