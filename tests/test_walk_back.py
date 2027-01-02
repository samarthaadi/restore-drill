"""Slice 3: a broken backup, an older one that works, and the record of the last proven one."""
import datetime as dt
import io
import json
import os
import shutil
import tarfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

from agent import ledger, model, night, web
from app import backup
from common import box, pg, settings
from ops import demo
from tests import helpers, test_night

MORE_NOTES = ("INSERT INTO memo (uid, creator_id, content, visibility) SELECT 'more-' || g, 1, 'Note ' || md5(g::text), "
              "'PRIVATE' FROM generate_series(1, 230) g")       # a dump as large as the live one: the cut needs it


def day(text):
    """1 Jan, 02:00 UTC, as the headline says it."""
    at = settings.unstamp(text)
    return f"{at.day} {at:%b}, {at:%H:%M} UTC"


def rows(manifest, **change):
    """The rows of the backup of MANIFEST in the four tables a high water holds, changed by CHANGE."""
    return {**{t: manifest["tables"][t]["rows"] for t in ("memo", "attachment", "user", "space")
               if t in manifest["tables"]}, **change}


class Nights(test_night.Night):
    """Several nights of backups in the small Box. Tonight's is day 0, the night before is day 1, and so on."""

    def setUp(self):
        super().setUp()
        self.taken = settings.unstamp(self.manifest["backup_id"])

    def add(self, days=0, cut=False, planted=False, source=None, leave_out=()):
        """A backup taken DAYS days before tonight's. cut: half the dump, hashed after the cut, so only a restore
        can tell. source: (folder, manifest) of another backup than the healthy one. Gives its manifest."""
        folder, manifest = source or (self.work, self.manifest)
        work, taken = helpers.workdir(self), self.taken - dt.timedelta(days=days)
        for name in ("memos.dump", "files.tar.gz"):
            shutil.copy(os.path.join(folder, name), work)
        dump = os.path.join(work, "memos.dump")
        if cut:
            os.truncate(dump, os.path.getsize(dump) // 2)
        manifest = {**manifest, "backup_id": settings.stamp(taken), "taken_at": ledger.iso(taken),
                    "dump": {"name": "memos.dump", "bytes": os.path.getsize(dump), "sha256": pg.sha256(dump)}}
        backup.send(work, manifest, note="Broken on purpose, for this test.\n" if planted else None)
        parent = self.box.folder_named("restore-drill", "backups", manifest["backup_id"])
        for i in [i for i, f in self.box.files.items() if f["parent"] == parent and f["name"] in leave_out]:
            del self.box.files[i]
        return manifest

    def prove(self, manifest, run_id="2026-12-01T050002Z", **extra):
        """Puts a last-good record for this backup in Box, as an earlier drill would have, with EXTRA in it."""
        root = self.box.folder_named("restore-drill")
        parent = self.box.folder_named("restore-drill", "last-good") or self.box.add_folder("last-good", root)
        record = {"format": 1, "backup_id": manifest["backup_id"], "taken_at": manifest["taken_at"],
                  "proven_at": "2026-12-01T05:00:41Z", "run_id": run_id, "dump_sha256": manifest["dump"]["sha256"],
                  "files_sha256": manifest["files"]["sha256"], "tables": manifest["tables"],
                  "facts": manifest["facts"], "photos": "not_checked", **extra}
        self.box.add_file(run_id + ".json", parent, json.dumps(record).encode())
        return record

    def last_good(self):
        """The last-good files in Box: {name: bytes}."""
        parent = self.box.folder_named("restore-drill", "last-good")
        return {f["name"]: f["data"] for f in self.box.files.values() if parent and f["parent"] == parent}

    def drilled(self, *argv, kind="manual"):
        """One drill, and its record. Every try must have been on a freshly wiped bench."""
        before = self.bench.restores
        self.code = self.drill(*argv, kind=kind)
        run = self.runs()[-1]
        self.assertEqual(self.bench.restores - before, len(run["attempts"]), self.lines)
        for attempt in run["attempts"]:
            self.assertEqual((attempt["wipe"]["new_instance"], attempt["wipe"]["marker_gone"]), (True, True))
            self.assertEqual(attempt["isolation"], {"internet": "blocked", "connections": 0})
        return run

    def assert_verdict(self, run, verdict, reason):
        self.assertEqual((run["verdict"], run["reason"]), (verdict, reason), self.lines)

    def tried(self, run):
        return [a["backup_id"] for a in run["attempts"]]

    def proven(self, run):
        return (run["last_proven"] or {}).get("backup_id")


class WalkBack(Nights):
    def test_newest_broken_next_good(self):
        good, bad = self.add(1), self.add(0, cut=True)
        run = self.drilled()
        self.assert_verdict(run, "broken", "restore_failed")
        self.assertEqual(self.code, 0)                            # a verdict, not a drill that failed
        self.assertEqual(run["backup_id"], bad["backup_id"])      # the verdict is about the newest one
        self.assertEqual(self.tried(run), [bad["backup_id"], good["backup_id"]])
        self.assertEqual(run["headline"], "Broken. The newest backup does not restore. The newest one that works is "
                                          f"from {day(good['backup_id'])}.")
        self.assertEqual(run["walk_back"], {"result": "found", "backup_id": good["backup_id"],
                                            "taken_at": good["taken_at"], "tried": 1})
        self.assertEqual(run["last_proven"], {"backup_id": good["backup_id"], "taken_at": good["taken_at"],
                                              "tried_tonight": True})
        self.assertIsInstance(run["recover_seconds"], (int, float))
        log = "\n".join(self.lines)
        self.assertRegex(log, r"verdict   broken    restore_failed    .*could not read from input file: end of file")
        self.assertRegex(log, rf"walk back {good['backup_id']}    recoverable    [\d.]+ s")
        self.assertIn("headline  " + run["headline"], log)
        self.assertNotIn(helpers.SECRET_WORD, log + json.dumps(run))

    def test_newest_does_not_open_next_good(self):
        # slice 8: it restores with the right row counts, but the app can't list its notes without memo.pinned
        good = self.add(1)
        db, _ = helpers.memos_db(self)
        helpers.sql("ALTER TABLE memo DROP COLUMN pinned", db, user="memos")
        work = helpers.workdir(self)
        manifest = backup.make(work, db)
        helpers.sql(f"DROP DATABASE {db} WITH (FORCE)")             # or the bench would count it as a leftover
        bad = self.add(0, source=(work, manifest))
        run = self.drilled()
        self.assert_verdict(run, "broken", "app_did_not_open")
        self.assertEqual(self.tried(run), [bad["backup_id"], good["backup_id"]])
        self.assertEqual(self.proven(run), good["backup_id"])
        self.assertEqual(run["headline"], "Broken. The app does not open or does not show its notes. The newest "
                                          f"one that works is from {day(good['backup_id'])}.")
        [app] = [c for c in run["attempts"][0]["checks"] if c["id"] == "app_opens"]
        self.assertEqual((app["status"], app["detail"]), ("fail", "Memos answered 500"))
        [app] = [c for c in run["attempts"][1]["checks"] if c["id"] == "app_opens"]
        self.assertEqual(app["status"], "pass")

    def test_the_record_it_leaves(self):
        good, _ = self.add(1), self.add(0, cut=True)
        run = self.drilled()
        [(name, data)] = self.last_good().items()
        self.assertEqual(name, run["run_id"] + ".json")
        record = json.loads(data)
        self.assertEqual(ledger._time(record.pop("proven_at")) is not None, True)
        self.assertEqual(record, {"format": 1, "backup_id": good["backup_id"], "taken_at": good["taken_at"],
                                  "run_id": run["run_id"], "dump_sha256": good["dump"]["sha256"],
                                  "files_sha256": good["files"]["sha256"], "tables": good["tables"],
                                  "facts": good["facts"], "photos": "pass", "recipe": helpers.DEFAULT_RECIPE,   # slice 4
                                  "high_water": rows(good), "approved": None})                               # slice 10

    def test_the_page_shows_the_newest_backup_not_the_older_one(self):
        good, _ = self.add(1), self.add(0, cut=True)
        view = web.public_view(self.drilled(), self.now)
        statuses = {c["label"]: c["status"] for c in view["checks"]}
        self.assertEqual(statuses["The database restores"], "fail")
        self.assertEqual(view["last_proven_at"], good["taken_at"])
        self.assertEqual(view["loss_text"], "If the app broke now, you'd lose at most 27 hours.")     # a day and 3 hours
        self.assertNotIn(good["backup_id"], json.dumps(view))

    def test_three_broken_fourth_good(self):
        manifests = [self.add(3)] + [self.add(d, cut=True) for d in (2, 1, 0)]
        run = self.drilled()
        self.assert_verdict(run, "broken", "restore_failed")
        self.assertEqual(self.tried(run), [m["backup_id"] for m in reversed(manifests)])
        self.assertEqual(self.proven(run), manifests[0]["backup_id"])
        [record] = self.last_good().values()
        self.assertEqual(json.loads(record)["backup_id"], manifests[0]["backup_id"])   # never a broken one

    def test_none_good(self):
        for d in (2, 1, 0):
            self.add(d, cut=True)
        run = self.drilled()
        self.assert_verdict(run, "broken", "restore_failed")
        self.assertEqual((len(run["attempts"]), run["last_proven"], self.last_good()), (3, None, {}))
        self.assertEqual(run["walk_back"], {"result": "none", "backup_id": None, "taken_at": None, "tried": 2})
        self.assertEqual(run["headline"], "Broken. The newest backup does not restore. No older backup we tried works.")
        self.assertIsNone(run.get("recover_seconds"))

    def test_no_older_backup(self):
        self.add(0, cut=True)
        run = self.drilled()
        self.assertEqual(run["walk_back"], {"result": "none", "backup_id": None, "taken_at": None, "tried": 0})
        self.assertEqual(run["headline"], "Broken. The newest backup does not restore. There is no older backup.")

    def test_the_last_proven_one_fails_too(self):
        self.add(2)                                               # good, but the bench is the suspect by now
        known = self.prove(self.add(1, cut=True))
        self.add(0, cut=True)
        before = self.last_good()
        run = self.drilled()
        self.assert_verdict(run, "not_tested", "bench_suspect")
        self.assertEqual(self.code, 1)
        self.assertEqual(len(run["attempts"]), 2)                 # no use trying more on a bench we don't trust
        self.assertEqual(run["headline"], "Not tested. The last good backup failed too, so the test machine is the "
                                          "likelier fault.")
        self.assertEqual(self.proven(run), known["backup_id"])
        self.assertEqual(self.last_good(), before)

    def test_five_older_ones_and_then_the_last_proven_one(self):
        known = self.add(8)
        self.prove(known)
        broken = [self.add(d, cut=True) for d in range(0, 8)]
        before = self.last_good()
        run = self.drilled()
        self.assert_verdict(run, "broken", "restore_failed")
        self.assertEqual(self.tried(run), [m["backup_id"] for m in broken[:6]] + [known["backup_id"]])
        self.assertEqual((run["walk_back"]["result"], run["walk_back"]["tried"]), ("found", 6))
        self.assertEqual(run["last_proven"], {"backup_id": known["backup_id"], "taken_at": known["taken_at"],
                                              "tried_tonight": True})
        self.assertEqual(self.last_good(), before)                # not newer than the current one: no new record

    def test_stops_after_five_without_a_last_proven_one(self):
        self.add(6)
        broken = [self.add(d, cut=True) for d in range(0, 6)]
        run = self.drilled()
        self.assertEqual(self.tried(run), [m["backup_id"] for m in broken])
        self.assertEqual(run["walk_back"]["result"], "none")

    def test_the_last_proven_one_is_not_tried_twice(self):
        self.add(3)
        known = self.add(2)
        self.prove(known)
        middle, newest = self.add(1, cut=True), self.add(0, cut=True)
        run = self.drilled()
        self.assertEqual(self.tried(run), [m["backup_id"] for m in (newest, middle, known)])
        self.assertEqual(run["walk_back"]["result"], "found")

    def test_a_found_one_newer_than_the_last_proven_one_takes_its_place(self):
        self.prove(self.add(3))
        before = self.last_good()
        good, _ = self.add(1), self.add(0, cut=True)
        run = self.drilled()
        after = self.last_good()
        self.assertEqual(self.proven(run), good["backup_id"])
        self.assertEqual(set(after) - set(before), {run["run_id"] + ".json"})
        for name, data in before.items():
            self.assertEqual(after[name], data)                   # the old record is never rewritten
        self.assertEqual(ledger.last_good()["backup_id"], good["backup_id"])

    def test_the_last_proven_one_is_gone_from_box(self):
        # Someone deleted it by hand. The page must not go on promising a backup that isn't there.
        gone = {**self.manifest, "backup_id": settings.stamp(self.taken - dt.timedelta(hours=6)),
                "taken_at": ledger.iso(self.taken - dt.timedelta(hours=6))}
        good, _ = self.add(1), self.add(0, cut=True)
        self.prove(gone)
        run = self.drilled()
        self.assert_verdict(run, "broken", "restore_failed")
        self.assertEqual(self.proven(run), good["backup_id"])
        self.assertEqual(ledger.last_good()["backup_id"], good["backup_id"])

    def test_the_last_proven_one_is_damaged_in_box(self):
        # Its own damage, not the bench's: the walk goes on, and what it finds takes its place.
        good = self.add(2)
        damaged = self.add(1, leave_out=("memos.dump",))
        self.prove(damaged)
        newest = self.add(0, cut=True)
        run = self.drilled()
        self.assert_verdict(run, "broken", "restore_failed")
        self.assertEqual(self.tried(run), [newest["backup_id"], good["backup_id"]])
        self.assertEqual(run["last_proven"], {"backup_id": good["backup_id"], "taken_at": good["taken_at"],
                                              "tried_tonight": True})
        self.assertEqual(ledger.last_good()["backup_id"], good["backup_id"])

    GONE = "The last good backup is gone from Box or damaged there."

    def assert_nothing_is_promised(self, run):
        self.assertEqual(run["last_proven"], {"unusable": True})
        view = web.public_view(run, self.now)
        self.assertEqual((view["last_proven_at"], view["loss_text"]), (None, self.GONE))
        self.assertIn(f"- Last good backup: {self.GONE}", ledger.markdown(run))
        self.assertNotIn("Loss at drill time", ledger.markdown(run))

    def test_the_last_proven_one_is_damaged_and_nothing_else_works(self):
        self.prove(self.add(1, leave_out=("memos.dump",)))
        self.add(0, cut=True)
        run = self.drilled()
        self.assert_verdict(run, "broken", "restore_failed")
        self.assertEqual(run["walk_back"]["result"], "none")
        self.assert_nothing_is_promised(run)

    def test_the_last_proven_one_is_gone_and_nothing_else_works(self):
        at = self.taken - dt.timedelta(hours=6)
        self.add(1, cut=True), self.add(0, cut=True)
        self.prove({**self.manifest, "backup_id": settings.stamp(at), "taken_at": ledger.iso(at)})
        run = self.drilled()
        self.assert_verdict(run, "broken", "restore_failed")
        self.assert_nothing_is_promised(run)

    def test_the_last_proven_ones_files_were_replaced(self):
        # Same folder name, other files: not what was proven, so its failure says nothing about the bench.
        good, replaced = self.add(2), self.add(1, cut=True)
        self.prove({**replaced, "dump": self.manifest["dump"]})
        newest = self.add(0, cut=True)
        run = self.drilled()
        self.assert_verdict(run, "broken", "restore_failed")
        self.assertEqual(self.tried(run), [newest["backup_id"], good["backup_id"]])
        self.assertRegex("\n".join(self.lines), rf"walk back {replaced['backup_id']}    broken    checksum_differs")
        self.assertEqual(ledger.last_good()["backup_id"], good["backup_id"])

    def test_tonights_is_the_last_proven_one_with_other_files(self):
        tonight = self.add(0)                                     # it would restore, but these aren't the proven bytes
        self.prove({**tonight, "files": {**tonight["files"], "sha256": "0" * 64}})
        run = self.drilled()
        self.assert_verdict(run, "broken", "checksum_differs")
        self.assertEqual(run["attempts"], [])
        self.assert_nothing_is_promised(run)

    def test_tonights_is_the_last_proven_one_and_fails(self):
        # It passed earlier today and is the same file: the bench is the likelier fault.
        self.add(1)
        self.prove(self.add(0))
        before = self.last_good()
        answer = {"state": "done", "timings": {}, "profile": None, "usual_check": {"list_exit": 0}, "arrived": {"memo": 0},
                  "checks": [{"id": "restores", "label": "", "status": "fail", "detail": "odd", "expected": None,
                              "actual": None}]}
        with mock.patch.object(night.bench_client, "attempt", return_value=answer):
            run = self.drilled()
        self.assert_verdict(run, "not_tested", "bench_suspect")
        self.assertEqual((self.code, len(run["attempts"]), self.last_good()), (1, 1, before))
        self.assertIsNone(run.get("walk_back"))

    def test_unfinished_and_incomplete_older_ones(self):
        good = self.add(3)
        incomplete = self.add(2, leave_out=("memos.dump",))
        unfinished, newest = self.add(1, leave_out=("manifest.json",)), self.add(0, cut=True)
        run = self.drilled()
        self.assertEqual(self.tried(run), [newest["backup_id"], good["backup_id"]])        # these reached the bench
        self.assertEqual(run["walk_back"]["tried"], 2)            # the incomplete one was tried; an upload isn't a backup
        self.assertEqual(self.proven(run), good["backup_id"])
        self.assertNotIn(f"walk back {unfinished['backup_id']}", "\n".join(self.lines))
        self.assertRegex("\n".join(self.lines), rf"walk back {incomplete['backup_id']}    broken")

    def test_a_backup_changed_after_it_was_made(self):
        good = self.add(1)
        backup.send(self.work, {**self.manifest, "dump": {**self.manifest["dump"], "sha256": "0" * 64}})
        run = self.drilled()
        self.assert_verdict(run, "broken", "checksum_differs")
        self.assertEqual(self.tried(run), [good["backup_id"]])
        self.assertEqual(run["walk_back"]["result"], "found")
        view = web.public_view(run, self.now)                     # the older one's passes are not tonight's
        self.assertEqual((view["checks"], view["notes_restored"], view["usual_checks"]), ([], None, []))

    def test_cut_short_by_the_drill(self):
        known, _ = self.add(1), self.add(0, cut=True)
        self.prove(known)
        before, original = self.last_good(), night.bench_client.send_files

        def send_files(folder, manifest):
            if manifest["backup_id"] == known["backup_id"]:
                raise night.bench_client.BenchError("no answer")
            return original(folder, manifest)
        with mock.patch.object(night.bench_client, "send_files", send_files):
            run = self.drilled()
        self.assert_verdict(run, "broken", "restore_failed")      # the verdict on the newest one stays
        self.assertEqual(run["walk_back"]["result"], "cut_short")
        self.assertEqual(run["headline"], "Broken. The newest backup does not restore. We couldn't check older "
                                          "backups tonight.")
        self.assertEqual((self.proven(run), run["last_proven"]["tried_tonight"]), (known["backup_id"], False))
        self.assertEqual(self.last_good(), before)

    def test_box_goes_down_on_the_way(self):
        self.add(1), self.add(0, cut=True)
        original = night.bench_client.attempt

        def attempt(*args, **kwargs):
            self.box.outage = lambda: 500
            return original(*args, **kwargs)
        with mock.patch.object(night.bench_client, "attempt", attempt):
            run = self.drilled()
        self.assert_verdict(run, "broken", "restore_failed")
        self.assertEqual((run["walk_back"]["result"], run["last_proven"]), ("cut_short", None))

    def test_no_backup_and_the_last_proven_one_fails(self):
        # The bench is the suspect, but that no backup arrived is true whatever the bench does.
        self.prove(self.add(1, cut=True))
        run = self.drilled()
        self.assert_verdict(run, "no_backup", "none_arrived")
        self.assertEqual(run["walk_back"]["result"], "cut_short")
        self.assertEqual(run["headline"], "No backup arrived. We couldn't check older backups tonight.")

    def test_a_crash_on_the_way_is_not_a_verdict(self):
        self.add(1), self.add(0, cut=True)
        original, asked = night.download, []

        def download(*args, **kwargs):
            asked.append(1)
            if len(asked) == 2:
                raise RuntimeError("boom")
            return original(*args, **kwargs)
        with mock.patch.object(night, "download", download), self.assertRaises(RuntimeError):
            self.drill()
        [run] = self.runs()
        self.assertEqual((run["state"], run["verdict"], run["reason"]), ("done", "not_tested", "interrupted"))
        self.assertEqual(self.last_good(), {})


class LastProven(Nights):
    def test_a_good_night(self):
        tonight = self.add(0)
        run = self.drilled()
        self.assert_verdict(run, "recoverable", "ok")
        self.assertIsNone(run.get("walk_back"))
        self.assertEqual(run["last_proven"], {"backup_id": tonight["backup_id"], "taken_at": tonight["taken_at"],
                                              "tried_tonight": True})
        self.assertEqual(list(self.last_good()), [run["run_id"] + ".json"])
        before = self.last_good()
        run = self.drilled()                                      # the same backup again: nothing newer to record
        self.assert_verdict(run, "recoverable", "ok")
        self.assertEqual(run["last_proven"]["tried_tonight"], True)
        self.assertEqual(self.last_good(), before)

    def test_the_next_night_adds_a_record(self):
        self.prove(self.add(1))
        before, tonight = self.last_good(), self.add(0)
        run = self.drilled()
        after = self.last_good()
        self.assertEqual(len(after), 2)
        self.assertEqual({n: after[n] for n in before}, before)
        self.assertEqual(json.loads(after[run["run_id"] + ".json"])["backup_id"], tonight["backup_id"])

    def test_a_record_that_cannot_be_saved_promises_nothing(self):
        # Restore will use the record in Box, so the page must not name a backup that isn't in it.
        known = self.add(1)
        self.prove(known)
        self.add(0)
        original = box.upload

        def upload(folder_id, name, data):
            if folder_id == self.box.folder_named("restore-drill", "last-good"):
                raise box.BoxError("refused")
            return original(folder_id, name, data)
        with mock.patch.object(box, "upload", upload):
            run = self.drilled()
        self.assert_verdict(run, "recoverable", "ok")
        self.assertEqual((self.code, run["report_saved"]), (0, True))
        self.assertEqual(self.proven(run), known["backup_id"])
        self.assertEqual(len(self.last_good()), 1)

    def test_a_plain_rehearsal_leaves_no_record_either(self):
        # It is never the page's headline, so Restore would use a backup that the page doesn't name.
        known = self.add(1)
        self.prove(known)
        before = self.last_good()
        self.add(0)
        for kind in ("rehearsal", "gate"):
            with self.subTest(kind):
                run = self.drilled(kind=kind)
                self.assert_verdict(run, "recoverable", "ok")
                self.assertEqual((self.proven(run), self.last_good()), (known["backup_id"], before))

    def test_a_rehearsal_leaves_no_record(self):
        good = self.add(1)
        before = json.dumps([self.box.folders, sorted(self.box.files)])
        run = self.drilled("--pretend", "no_backup", kind="rehearsal")
        self.assert_verdict(run, "no_backup", "none_arrived")
        self.assertEqual((run["walk_back"]["result"], run["walk_back"]["backup_id"]), ("found", good["backup_id"]))
        self.assertIsNone(run["last_proven"])                     # nothing was written, so nothing is promised
        self.assertEqual(json.dumps([self.box.folders, sorted(self.box.files)]), before)


class Planted(Nights):
    def test_a_crash_does_not_lose_the_badge(self):
        original = night.download
        for when in (2, 1):                                       # on the older backup, then already on tonight's
            with self.subTest(when):
                shutil.rmtree(os.path.join(settings.BASE, "runs"), ignore_errors=True)
                self.add(1), self.add(0, cut=True, planted=True)
                asked = []

                def download(*args, **kwargs):
                    asked.append(1)
                    if len(asked) == when:
                        raise OSError("no space")
                    return original(*args, **kwargs)
                with mock.patch.object(night, "download", download), self.assertRaises(OSError):
                    self.drill()
                [run] = self.runs()
                self.assertEqual(run["reason"], "interrupted")
                self.assertIs(web.public_view(run, self.now)["planted"], True)

    def test_the_note_does_not_change_the_verdict(self):
        for cut, expected in ((False, ("recoverable", "ok")), (True, ("broken", "restore_failed"))):
            for planted in (False, True):
                with self.subTest(cut=cut, planted=planted):
                    for i in list(self.box.files):
                        del self.box.files[i]
                    shutil.rmtree(os.path.join(settings.BASE, "runs"), ignore_errors=True)
                    self.add(0, cut=cut, planted=planted)
                    run = self.drilled()
                    self.assert_verdict(run, *expected)
                    self.assertIs(web.public_view(run, self.now)["planted"], planted)

    def test_the_badge_is_about_the_newest_backup(self):
        self.add(1, planted=True), self.add(0, cut=True)
        run = self.drilled()
        self.assertEqual(run["walk_back"]["result"], "found")
        self.assertIs(web.public_view(run, self.now)["planted"], False)

    def test_nobody_looks_at_the_note_before_the_verdict(self):
        self.add(0, planted=True)
        looked, real_backups, real_attempt = [], night.box.backups, night.bench_client.attempt

        class Files(dict):
            """A folder's files, which remembers when PLANTED.txt is asked for."""
            def _note(self, name):
                if name == "PLANTED.txt":
                    looked.append("note")

            def __contains__(self, name):
                self._note(name)
                return super().__contains__(name)

            def __getitem__(self, name):
                self._note(name)
                return super().__getitem__(name)

            def get(self, name, default=None):
                self._note(name)
                return super().get(name, default)

        def backups():
            return [b._replace(files=Files(b.files)) for b in real_backups()]

        def attempt(*args, **kwargs):
            looked.append("bench")
            return real_attempt(*args, **kwargs)
        with mock.patch.object(night.box, "backups", backups), mock.patch.object(night.bench_client, "attempt", attempt):
            run = self.drilled()
        self.assertEqual(looked[0], "bench", looked)
        self.assertIn("note", looked)
        self.assertTrue(run["planted"])


class PhotosAndRecipe(Nights):
    """Slice 4: a missing photo is Broken and walks back; the recipe comes from the last proven record."""

    def without_a_photo(self, days):
        """A backup whose archive lacks one photo, hashed after, so only the photo check can tell."""
        work = helpers.workdir(self)
        shutil.copy(os.path.join(self.work, "memos.dump"), work)
        folder = os.path.join(helpers.workdir(self), "assets")
        shutil.copytree(os.path.join(settings.MEMOS_DATA, "assets"), folder)
        os.unlink(os.path.join(folder, sorted(os.listdir(folder))[0]))
        files = os.path.join(work, "files.tar.gz")
        with tarfile.open(files, "w:gz") as tar:
            tar.add(folder, arcname="assets")
        manifest = {**self.manifest, "files": {"name": "files.tar.gz", "bytes": os.path.getsize(files),
                                               "sha256": pg.sha256(files)}}
        return self.add(days, source=(work, manifest))

    def test_a_photo_missing_is_broken_and_walks_back(self):
        good, bad = self.add(1), self.without_a_photo(0)
        run = self.drilled()
        self.assert_verdict(run, "broken", "photo_files_missing")
        self.assertEqual(self.tried(run), [bad["backup_id"], good["backup_id"]])
        self.assertEqual(run["walk_back"]["result"], "found")
        self.assertEqual(run["headline"], "Broken. Photo files are missing or damaged. The newest one that works is "
                                          f"from {day(good['backup_id'])}.")
        view = web.public_view(run, self.now)
        self.assertEqual((view["photos_expected"], view["photos_found"]), (3, 2))     # how many are there
        facts = model.facts(run)                                  # what the model is told, and may say, about it
        self.assertEqual(facts["error"], "2 of 3 photo files are there and undamaged; 1 missing")
        self.assertEqual(facts["notes_restored"], facts["notes_expected"])
        self.assertTrue(model.acceptable("2 of the 3 photo files came back and 1 is missing.", facts))
        self.assertFalse(model.acceptable("7 photo files are missing.", facts))
        self.assertEqual(json.loads(list(self.last_good().values())[0])["backup_id"], good["backup_id"])

    def test_the_recipe_of_the_last_proven_one(self):
        known = self.add(1)
        record = self.prove(known)
        person = {**helpers.DEFAULT_RECIPE, "origin": "person"}
        parent = self.box.folder_named("restore-drill", "last-good")
        self.box.add_file("2026-12-02T050002Z.json", parent, json.dumps({**record, "recipe": person}).encode())
        self.add(0)
        sent = self.sent_recipes()
        run = self.drilled()
        self.assert_verdict(run, "recoverable", "ok")
        self.assertEqual(sent, [person])
        self.assertEqual(run["attempts"][-1]["recipe_origin"], "person")
        self.assertEqual(ledger.last_good()["recipe"], person)          # the new record keeps what worked

    def test_a_record_without_a_recipe_means_the_default(self):
        self.prove(self.add(1))                                  # a record from before slice 4
        self.add(0)
        sent = self.sent_recipes()
        self.drilled()
        self.assertEqual(sent, [helpers.DEFAULT_RECIPE])
        self.assertEqual(ledger.last_good()["recipe"], helpers.DEFAULT_RECIPE)

    def test_a_backup_from_before_the_photo_check(self):
        old = {k: v for k, v in self.manifest.items() if k != "photos"}
        self.add(0, source=(self.work, old))
        run = self.drilled()
        self.assert_verdict(run, "recoverable", "ok")
        self.assertEqual(ledger.last_good()["photos"], "not_checked")     # the page must not claim the photos


class HighWater(Nights):
    """Slice 10: every new record has a high water, raised from the record it was compared with, and approved: null."""

    def new_record(self, run):
        return json.loads(self.last_good()[run["run_id"] + ".json"])

    def test_a_first_good_night(self):
        tonight = self.add(0)
        record = self.new_record(self.drilled())
        self.assertEqual((record["high_water"], record["approved"]), (rows(tonight), None))
        self.assertEqual(set(record["high_water"]), {"memo", "attachment", "user", "space"})

    def test_the_next_night_raises_it_and_a_lower_count_does_not_lower_it(self):
        known = self.add(1)
        memo, attachment = known["tables"]["memo"]["rows"], known["tables"]["attachment"]["rows"]
        self.prove(known, high_water=rows(known, memo=memo + 1, attachment=attachment - 1))
        self.add(0)
        run = self.drilled()
        self.assert_verdict(run, "recoverable", "ok")             # one note fewer than the highest is no loss
        self.assertEqual(self.new_record(run)["high_water"], rows(known, memo=memo + 1))
        self.add(-1 / 24)
        self.assertEqual(self.new_record(self.drilled())["high_water"], rows(known, memo=memo + 1))

    def test_an_older_one_found_by_walking_back_starts_again(self):
        at = self.taken - dt.timedelta(hours=6)
        good, _ = self.add(1), self.add(0, cut=True)
        gone = {**self.manifest, "backup_id": settings.stamp(at), "taken_at": ledger.iso(at)}
        self.prove(gone, high_water=rows(gone, memo=500))         # gone from Box: nothing was compared with it
        run = self.drilled()
        self.assertEqual(self.proven(run), good["backup_id"])
        self.assertEqual(self.new_record(run)["high_water"], rows(good))
        before = self.last_good()
        run = self.drilled()                                      # the same night again: the found one passes again
        self.assert_verdict(run, "broken", "restore_failed")
        self.assertEqual(run["walk_back"]["result"], "found", self.lines)
        self.assertEqual(run["last_proven"], {"backup_id": good["backup_id"], "taken_at": good["taken_at"],
                                              "tried_tonight": True})
        self.assertEqual(self.last_good(), before)


class CutOff(unittest.TestCase):
    """ops.demo cut_off: a real backup of a copy of Memos, cut after pg_dump and before hashing."""

    def setUp(self):
        self.box = helpers.SmallBox(self)
        self.db, data = helpers.memos_db(self)
        helpers.use(self, {"RD_MEMOS_DB": self.db, "RD_MEMOS_DATA": data, "RD_MEMOS": os.environ["RD_TEST_MEMOS"],
                           "RD_SPRITE_ENV": "true", "RD_BOX_PATIENCE_S": "1",
                           "RD_APP_LOCK": os.path.join(helpers.workdir(self), "app.lock")})      # slice 4
        self.databases = helpers.sql("SELECT datname FROM pg_database ORDER BY 1")

    def cut_off(self):
        with redirect_stdout(io.StringIO()) as out:
            code = demo.main(["cut_off"])
        self.said = out.getvalue()
        self.assertNotIn(helpers.SECRET_WORD, self.said)
        self.assertEqual(helpers.sql("SELECT datname FROM pg_database ORDER BY 1"), self.databases)   # nothing left behind
        return code

    def uploaded(self):
        """[(name, data)] of the one backup folder in Box, in the order they arrived."""
        parent = self.box.folder_named("restore-drill", "backups")
        folders = [i for i, f in self.box.folders.items() if parent and f["parent"] == parent]
        return [(f["name"], f["data"]) for f in self.box.files.values() if f["parent"] in folders]

    def test_it_looks_fine_and_is_broken(self):
        helpers.sql(MORE_NOTES, self.db)
        rows = helpers.sql("SELECT count(*) FROM memo", self.db)
        self.assertEqual(self.cut_off(), 0, self.said)
        names = [name for name, _ in self.uploaded()]
        self.assertEqual(names[-2:], ["PLANTED.txt", "manifest.json"])           # the note is there before it counts
        self.assertEqual(sorted(names), ["PLANTED.txt", "files.tar.gz", "manifest.json", "memos.dump"])
        files = dict(self.uploaded())
        manifest = json.loads(files["manifest.json"])
        dump = os.path.join(helpers.workdir(self), "memos.dump")
        with open(dump, "wb") as f:
            f.write(files["memos.dump"])
        self.assertEqual((manifest["dump"]["bytes"], manifest["dump"]["sha256"]), (os.path.getsize(dump), pg.sha256(dump)))
        self.assertEqual(pg.list_exit(dump), 0)                                  # the quick look is fine
        self.assertNotEqual(pg.read_exit(dump), 0)                               # reading it to the end is not
        scratch = helpers.fresh_db(self)
        with self.assertRaisesRegex(pg.PgError, "could not read from input file: end of file"):
            pg.restore(scratch, dump)
        self.assertEqual(manifest["tables"]["memo"]["rows"], 243)                # what the job counted
        self.assertEqual(helpers.sql("SELECT count(*) FROM memo", self.db), rows)   # the live app is untouched
        self.assertIn(b"on purpose", files["PLANTED.txt"])

    def test_a_dump_too_small_to_fool_the_quick_look(self):
        # with 12 notes every cut hits the table of contents, and then --list fails as well
        self.assertEqual(self.cut_off(), 1)
        self.assertEqual(self.uploaded(), [])
        self.assertIn("STOP", self.said)

    def test_a_cut_that_would_still_restore(self):
        helpers.sql(MORE_NOTES, self.db)
        with mock.patch.object(pg, "read_exit", return_value=0) as asked:        # as if every cut could still be read
            self.assertEqual(self.cut_off(), 1)
        self.assertGreaterEqual(asked.call_count, 1)
        self.assertEqual(self.uploaded(), [])
        self.assertIn("STOP", self.said)

    def test_an_ordinary_backup_has_no_note(self):
        with redirect_stdout(io.StringIO()):
            self.assertEqual(backup.main([]), 0)
        self.assertEqual([name for name, _ in self.uploaded()], ["memos.dump", "files.tar.gz", "manifest.json"])


class WholeStory(Nights):
    """The live check of slice 3, on the small Box and the local bench."""

    def test_planted_caught_and_good_again(self):
        good = self.add(1)
        self.prove(good)
        db, data = helpers.memos_db(self)
        helpers.sql(MORE_NOTES, db)
        helpers.use(self, {"RD_MEMOS_DB": db, "RD_MEMOS_DATA": data,
                           "RD_APP_LOCK": os.path.join(helpers.workdir(self), "app.lock")})      # slice 4
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(demo.main(["cut_off"]), 0, out.getvalue())
        helpers.sql(f"DROP DATABASE {db} WITH (FORCE)")
        run = self.drilled()
        self.assert_verdict(run, "broken", "restore_failed")
        self.assertEqual(run["attempts"][0]["usual_check"], {"list_exit": 0})
        view = web.public_view(run, self.now)
        self.assertEqual(view["usual_checks"], [{"label": "The backup job said", "says": "finished"},
                                                {"label": "File in Box", "says": "yes"},
                                                {"label": "Quick look (pg_restore --list)", "says": "fine"}])
        self.assertEqual((view["notes_expected"], view["notes_restored"], view["planted"]), (243, 0, True))
        self.assertEqual(view["last_proven_at"], good["taken_at"])

        self.add(-1 / 24)                                         # an hour later, a normal backup
        run = self.drilled()
        self.assert_verdict(run, "recoverable", "ok")
        view = web.public_view(run, self.now)
        self.assertEqual((view["planted"], view["notes_restored"]), (False, 12))
        self.assertEqual(ledger.last_good()["backup_id"], run["backup_id"])


if __name__ == "__main__":
    unittest.main()
