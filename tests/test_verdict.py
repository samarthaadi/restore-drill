import datetime as dt
import itertools
import unittest
from unittest import mock

from agent import verdict
from common import box, settings
from tests import helpers

PASS = {"restores": "pass", "counts": "pass", "app_opens": "pass", "photo_files": "not_checked",
        "photos_open": "not_checked", "looks_like_last_proven": "not_checked"}


def night(checks=None, **change):
    """A night where everything went well, with CHANGE. checks: changes to PASS; None removes a check."""
    statuses = dict(PASS, **(checks or {}))
    n = {"interrupted": False, "box": "ok", "last_proven": "none", "arrival": "finished", "download": "ok",
         "bench": "ok", "checks": [{"id": i, "status": s} for i, s in statuses.items() if s is not None],
         "photo_list": False, "last_proven_fails_too": False, "replay_unfinished": False}
    n.update(change)
    return n


class Decide(unittest.TestCase):
    def test_all_good(self):
        self.assertEqual(verdict.decide(night()), ("recoverable", "ok"))

    def assert_decides(self, n, expected):
        self.assertEqual(verdict.decide(n), expected)

    # The table in verdicts.md, top to bottom
    def test_interrupted(self):
        self.assert_decides(night(interrupted=True), ("not_tested", "interrupted"))

    def test_box_unavailable(self):
        self.assert_decides(night(box="unavailable"), ("not_tested", "box_unavailable"))

    def test_box_signin(self):
        self.assert_decides(night(box="signin"), ("not_tested", "box_signin"))

    def test_last_proven_unreadable(self):
        self.assert_decides(night(last_proven="unreadable"), ("not_tested", "last_proven_unreadable"))

    def test_unfinished_upload(self):
        self.assert_decides(night(arrival="unfinished"), ("no_backup", "unfinished_upload"))

    def test_none_arrived(self):
        self.assert_decides(night(arrival="none"), ("no_backup", "none_arrived"))

    def test_transfer_failed(self):
        self.assert_decides(night(download="transfer_failed"), ("not_tested", "transfer_failed"))

    def test_backup_incomplete(self):
        self.assert_decides(night(download="incomplete"), ("broken", "backup_incomplete"))

    def test_checksum_differs(self):
        self.assert_decides(night(download="checksum_differs"), ("broken", "checksum_differs"))

    def test_wipe_not_proven(self):
        self.assert_decides(night(bench="wipe_not_proven"), ("not_tested", "wipe_not_proven"))

    def test_bench_not_isolated(self):
        self.assert_decides(night(bench="not_isolated"), ("not_tested", "bench_not_isolated"))

    def test_check_missing(self):
        self.assert_decides(night({"counts": "error"}), ("not_tested", "check_missing"))

    def test_bench_suspect(self):
        for check in ("restores", "counts", "app_opens", "photo_files"):
            self.assert_decides(night({check: "fail"}, last_proven="found", last_proven_fails_too=True),
                                ("not_tested", "bench_suspect"))

    def test_restore_failed(self):
        self.assert_decides(night({"restores": "fail"}), ("broken", "restore_failed"))

    def test_counts_differ(self):
        self.assert_decides(night({"counts": "fail"}), ("broken", "counts_differ"))

    def test_app_did_not_open(self):
        self.assert_decides(night({"app_opens": "fail"}), ("broken", "app_did_not_open"))

    def test_photo_files_missing(self):
        self.assert_decides(night({"photo_files": "fail"}), ("broken", "photo_files_missing"))

    def test_replay_not_finished(self):
        self.assert_decides(night({"photos_open": "fail"}, replay_unfinished=True), ("not_tested", "replay_not_finished"))

    def test_photos_do_not_open(self):
        self.assert_decides(night({"photos_open": "fail"}), ("looks_wrong", "photos_do_not_open"))

    def test_looks_wrong(self):
        self.assert_decides(night({"looks_like_last_proven": "fail"}, last_proven="found"), ("looks_wrong", "looks_wrong"))


class Order(unittest.TestCase):
    def test_first_problem_decides(self):
        self.assertEqual(verdict.decide(night({"restores": "fail", "counts": None})), ("broken", "restore_failed"))
        self.assertEqual(verdict.decide(night({"restores": "fail", "counts": "error"})), ("broken", "restore_failed"))
        self.assertEqual(verdict.decide(night({"counts": "fail", "photo_files": "fail"})), ("broken", "counts_differ"))

    def test_an_earlier_stage_decides(self):
        self.assertEqual(verdict.decide(night({"restores": "fail"}, download="checksum_differs")),
                         ("broken", "checksum_differs"))
        self.assertEqual(verdict.decide(night(box="signin", arrival="none")), ("not_tested", "box_signin"))

    def test_stages_after_the_first_problem_are_never_reached(self):
        stopped = {"bench": None, "checks": []}
        self.assertEqual(verdict.decide(night(download="checksum_differs", **stopped)), ("broken", "checksum_differs"))
        self.assertEqual(verdict.decide(night(arrival="none", download=None, **stopped)), ("no_backup", "none_arrived"))
        self.assertEqual(verdict.decide(night(box="signin", arrival=None, download=None, **stopped)),
                         ("not_tested", "box_signin"))
        self.assertEqual(verdict.decide(night(download=None, **stopped)), ("not_tested", "interrupted"))

    def test_the_order_in_the_list_does_not_matter(self):
        n = night({"restores": "fail", "counts": "error"})
        n["checks"].reverse()
        self.assertEqual(verdict.decide(n), ("broken", "restore_failed"))


class Missing(unittest.TestCase):
    def test_app_opens_is_built(self):
        self.assertIn("app_opens", verdict.BUILT)                     # slice 8
        for status in ("not_checked", None):
            self.assertNotEqual(verdict.decide(night({"app_opens": status})), ("recoverable", "ok"), status)

    def test_missing_check(self):
        for check in verdict.CHECK_ORDER:
            self.assertEqual(verdict.decide(night({check: None})), ("not_tested", "check_missing"), check)

    def test_not_checked_where_it_is_not_allowed(self):
        for check in ("restores", "counts", "app_opens"):           # app_opens from slice 8
            self.assertEqual(verdict.decide(night({check: "not_checked"})), ("not_tested", "check_missing"), check)

    def test_not_checked_where_it_is_allowed(self):
        # a check whose slice isn't built yet
        self.assertEqual(verdict.decide(night()), ("recoverable", "ok"))

    def test_photo_checks_once_built(self):
        with mock.patch.object(verdict, "BUILT", verdict.BUILT | verdict.PHOTO_CHECKS):
            self.assertEqual(verdict.decide(night()), ("recoverable", "ok"))     # an older backup without a list
            self.assertEqual(verdict.decide(night(photo_list=True)), ("not_tested", "check_missing"))

    def test_looks_like_needs_a_last_proven_one(self):
        self.assertEqual(verdict.decide(night()), ("recoverable", "ok"))         # none yet: nothing to compare with
        self.assertEqual(verdict.decide(night(last_proven="found")), ("not_tested", "check_missing"))
        self.assertEqual(verdict.decide(night({"looks_like_last_proven": "pass"}, last_proven="found")),
                         ("recoverable", "ok"))
        self.assertEqual(verdict.decide(night({"looks_like_last_proven": "fail"})), ("looks_wrong", "looks_wrong"))

    def test_odd_statuses(self):
        for status in ("PASS", "ok", "passed", "", 1, True, None, ["pass"]):
            self.assertEqual(verdict.decide(night({"restores": status})), ("not_tested", "check_missing"), status)

    def test_a_check_given_twice(self):
        n = night()
        n["checks"].append({"id": "restores", "status": "fail"})
        self.assertEqual(verdict.decide(n), ("not_tested", "check_missing"))
        n = night()
        n["checks"].append({"id": "restores", "status": "pass"})
        self.assertEqual(verdict.decide(n), ("recoverable", "ok"))

    def test_odd_checks(self):
        for checks in (None, "pass", {}, [None, "x", 1], [{"status": "pass"}]):
            self.assertEqual(verdict.decide(night(checks=None) | {"checks": checks}), ("not_tested", "check_missing"))

    def test_other_checks_are_ignored(self):
        n = night()
        n["checks"] += [{"id": "arrived", "status": "fail"}, {"id": "same_file", "status": "error"}]
        self.assertEqual(verdict.decide(n), ("recoverable", "ok"))

    def test_unknown_or_missing_stages(self):
        for change in ({"interrupted": None}, {"interrupted": "no"}, {"box": None}, {"box": "OK"},
                       {"arrival": "late"}, {"download": True}, {"bench": ""}, {"last_proven": None}):
            self.assertEqual(verdict.decide(night(**change)), ("not_tested", "interrupted"), change)
        n = night()
        del n["bench"]
        self.assertEqual(verdict.decide(n), ("not_tested", "interrupted"))


class PhotoFilesBuilt(unittest.TestCase):
    """Slice 4: photo_files is a real check once the backup has a photo list."""

    def test_built(self):
        self.assertIn("photo_files", verdict.BUILT)
        self.assertNotIn("photos_open", verdict.BUILT)                  # slice 9

    def test_with_a_list(self):
        self.assertEqual(verdict.decide(night(photo_list=True)), ("not_tested", "check_missing"))
        self.assertEqual(verdict.decide(night({"photo_files": "pass"}, photo_list=True)), ("recoverable", "ok"))
        self.assertEqual(verdict.decide(night({"photo_files": "fail"}, photo_list=True)), ("broken", "photo_files_missing"))
        self.assertEqual(verdict.decide(night({"photo_files": None}, photo_list=True)), ("not_tested", "check_missing"))

    def test_an_older_backup_without_a_list(self):
        self.assertEqual(verdict.decide(night()), ("recoverable", "ok"))


def utc(*args):
    return dt.datetime(*args, tzinfo=dt.timezone.utc)


class Due(unittest.TestCase):
    def setUp(self):
        helpers.use(self, {"RD_BASE": helpers.workdir(self)})

    def config(self, **values):
        settings.write_json(settings.config_path(), values)

    def test_around_two(self):
        self.config(timezone="UTC", backup_at="02:00")
        self.assertEqual(verdict.due(utc(2027, 1, 2, 1, 59, 59)), utc(2027, 1, 1, 2, 0))
        self.assertEqual(verdict.due(utc(2027, 1, 2, 2, 0, 0)), utc(2027, 1, 2, 2, 0))
        self.assertEqual(verdict.due(utc(2027, 1, 2, 2, 0, 1)), utc(2027, 1, 2, 2, 0))
        self.assertEqual(verdict.due(utc(2027, 1, 2, 23, 59)), utc(2027, 1, 2, 2, 0))

    def test_no_config_yet(self):
        self.assertEqual(verdict.due(utc(2027, 1, 2, 5, 0)), utc(2027, 1, 2, 2, 0))

    def test_other_zone(self):
        self.config(timezone="Asia/Kolkata", backup_at="02:00")           # 02:00 there is 20:30 UTC the day before
        self.assertEqual(verdict.due(utc(2027, 1, 2, 5, 0)), utc(2027, 1, 1, 20, 30))
        self.assertEqual(verdict.due(utc(2027, 1, 1, 20, 29)), utc(2026, 12, 31, 20, 30))

    def test_summer_time(self):
        self.config(timezone="Europe/London", backup_at="02:00")
        self.assertEqual(verdict.due(utc(2027, 7, 1, 5, 0)), utc(2027, 7, 1, 1, 0))       # BST: 02:00 is 01:00 UTC
        self.assertEqual(verdict.due(utc(2027, 1, 1, 5, 0)), utc(2027, 1, 1, 2, 0))
        self.config(timezone="America/New_York", backup_at="02:00")
        # 14 March 2027 there, 02:00 doesn't exist (02:00 becomes 03:00). It is still due once that day.
        self.assertEqual(verdict.due(utc(2027, 3, 14, 12, 0)), utc(2027, 3, 14, 7, 0))
        self.assertEqual(verdict.due(utc(2027, 3, 15, 12, 0)), utc(2027, 3, 15, 6, 0))

    def test_a_time_without_a_zone(self):
        with self.assertRaises(ValueError):
            verdict.due(dt.datetime(2027, 1, 2, 5, 0))


def folder(backup_id, finished=True):
    return box.Backup(backup_id, "1", {}, finished)


class Arrived(unittest.TestCase):
    NOW = utc(2027, 1, 2, 5, 0, 2)

    def setUp(self):
        helpers.use(self, {"RD_BASE": helpers.workdir(self)})

    def test_finished(self):
        tonight = folder("2027-01-02T020003Z")
        self.assertEqual(verdict.arrived([tonight, folder("2027-01-01T020003Z")], self.NOW), ("finished", tonight))

    def test_yesterday_afternoon_does_not_hide_a_missed_night(self):
        self.assertEqual(verdict.arrived([folder("2027-01-01T153000Z"), folder("2027-01-01T020003Z")], self.NOW),
                         ("none", None))

    def test_unfinished(self):
        self.assertEqual(verdict.arrived([folder("2027-01-02T020003Z", False), folder("2027-01-01T020003Z")],
                                         self.NOW), ("unfinished", None))

    def test_a_finished_one_counts_even_with_a_later_unfinished_one(self):
        good = folder("2027-01-02T020003Z")
        self.assertEqual(verdict.arrived([folder("2027-01-02T040000Z", False), good], self.NOW), ("finished", good))

    def test_exactly_at_two(self):
        at_two = folder("2027-01-02T020000Z")
        self.assertEqual(verdict.arrived([at_two], self.NOW), ("finished", at_two))
        self.assertEqual(verdict.arrived([folder("2027-01-02T015959Z")], self.NOW), ("none", None))

    def test_nothing(self):
        self.assertEqual(verdict.arrived([], self.NOW), ("none", None))

    def test_newest_finished(self):
        early, late = folder("2027-01-02T020003Z"), folder("2027-01-02T030000Z")
        self.assertEqual(verdict.arrived([early, late], self.NOW), ("finished", late))


class Words(unittest.TestCase):
    def run_record(self, verdict_, reason, photos_open="not_checked"):
        return {"verdict": verdict_, "reason": reason,
                "attempts": [{"checks": [{"id": "photos_open", "status": photos_open}]}]}

    def test_photos_not_opened(self):
        self.assertEqual(verdict.headline(self.run_record("recoverable", "ok")), "Recoverable. Photos not opened.")
        self.assertEqual(verdict.headline(self.run_record("recoverable", "ok", "pass")), "Recoverable.")

    def test_every_row_has_words(self):
        for verdict_, reason, _ in verdict.ROWS:
            words = verdict.headline(self.run_record(verdict_, reason))
            self.assertTrue(words.startswith({"recoverable": "Recoverable.", "looks_wrong": "Restores, but looks wrong.",
                                              "broken": "Broken.", "no_backup": "No backup arrived.",
                                              "not_tested": "Not tested."}[verdict_]), (reason, words))

    def test_words_the_plan_names(self):
        self.assertEqual(verdict.headline(self.run_record("not_tested", "box_unavailable")),
                         "Not tested. Box could not be reached.")
        self.assertEqual(verdict.headline(self.run_record("not_tested", "bench_not_isolated")),
                         "Not tested. The test machine was not offline.")
        self.assertEqual(verdict.headline(self.run_record("no_backup", "none_arrived")), "No backup arrived.")
        self.assertEqual(verdict.headline(self.run_record("broken", "app_did_not_open")),
                         "Broken. The app does not open or does not show its notes.")

    def test_what_walking_back_found(self):
        found = {"result": "found", "backup_id": "2027-01-01T020003Z", "taken_at": "2027-01-01T02:00:03Z", "tried": 1}
        says = lambda verdict_, reason, walk: verdict.headline({**self.run_record(verdict_, reason), "walk_back": walk})
        self.assertEqual(says("broken", "restore_failed", found), "Broken. The newest backup does not restore. "
                         "The newest one that works is from 1 Jan, 02:00 UTC.")
        self.assertEqual(says("no_backup", "none_arrived", {**found, "taken_at": "2026-12-31T14:05:59Z"}),
                         "No backup arrived. The newest one that works is from 31 Dec, 14:05 UTC.")
        none = {"result": "none", "backup_id": None, "taken_at": None, "tried": 2}
        self.assertEqual(says("broken", "counts_differ", none),
                         "Broken. Rows are missing after the restore. No older backup we tried works.")
        self.assertEqual(says("no_backup", "none_arrived", {**none, "tried": 0}),
                         "No backup arrived. There is no older backup.")
        self.assertEqual(says("broken", "restore_failed", {**none, "result": "cut_short"}),
                         "Broken. The newest backup does not restore. We couldn't check older backups tonight.")
        self.assertEqual(says("looks_wrong", "looks_wrong", found), "Restores, but looks wrong. It does not look like the "
                         "last good backup. The newest one that works is from 1 Jan, 02:00 UTC.")
        for verdict_, reason in (("recoverable", "ok"), ("not_tested", "bench_suspect")):
            self.assertEqual(says(verdict_, reason, found), says(verdict_, reason, None))      # nothing to add there

    def test_odd_walks_back_say_nothing(self):
        for walk in (None, "x", [], {}, {"result": "<b>"}, {"result": "found"}, {"result": "found", "taken_at": "soon"},
                     {"result": "found", "taken_at": "2027-13-01T02:00:03Z"}, {"result": ["found"]}):
            self.assertEqual(verdict.headline({**self.run_record("broken", "restore_failed"), "walk_back": walk}),
                             "Broken. The newest backup does not restore.", walk)

    def test_odd_records(self):
        for run in ({}, {"verdict": "recoverable", "reason": "something_new"}, {"verdict": "great", "reason": "ok"},
                    {"verdict": "broken", "reason": "ok"}):
            self.assertEqual(verdict.headline(run), "The last result could not be read.", run)
        self.assertEqual(verdict.headline({"verdict": "recoverable", "reason": "ok", "attempts": "x"}),
                         "Recoverable. Photos not opened.")         # unknown is never "opened"

    def test_loss(self):
        taken = "2027-01-01T02:00:03Z"
        at = lambda minutes, seconds=3: utc(2027, 1, 1, 2, 0, seconds) + dt.timedelta(minutes=minutes)
        self.assertEqual(verdict.loss_text(taken, at(59)), "If the app broke now, you'd lose less than an hour.")
        self.assertEqual(verdict.loss_text(taken, at(61)), "If the app broke now, you'd lose at most 2 hours.")
        self.assertEqual(verdict.loss_text(taken, at(60)), "If the app broke now, you'd lose at most 1 hour.")
        self.assertEqual(verdict.loss_text(taken, at(60, 4)), "If the app broke now, you'd lose at most 2 hours.")
        self.assertEqual(verdict.loss_text(taken, at(20 * 60 - 1)), "If the app broke now, you'd lose at most 20 hours.")
        self.assertEqual(verdict.loss_text(taken, at(-30)), "If the app broke now, you'd lose less than an hour.")

    def test_loss_of_an_odd_time(self):
        for taken in (None, "", "yesterday", "2027-01-01 02:00:03", 5):
            with self.assertRaises(ValueError):
                verdict.loss_text(taken, utc(2027, 1, 1, 5, 0))


STAGE_VALUES = {"interrupted": (False, True, None), "box": ("ok", "unavailable", "signin", None),
                "last_proven": ("found", "none", "unreadable", None), "arrival": ("finished", "unfinished", "none", None),
                "download": ("ok", "transfer_failed", "incomplete", "checksum_differs", None),
                "bench": ("ok", "wipe_not_proven", "not_isolated", None)}
STATUSES = ("pass", "fail", "error", "not_checked", None)          # None: the check is missing
CONTEXT = list(itertools.product((False, True), repeat=3))          # photo_list, fails_too, replay_unfinished


def combinations():
    """Every stage outcome with a few check results, then every check result with the stages that reach the
    checks. Beyond that, later inputs can't matter, because the drill stops at the first problem."""
    names = list(STAGE_VALUES)
    few = [dict(PASS), {**PASS, "restores": "fail"}, {c: None for c in PASS}]
    for values in itertools.product(*STAGE_VALUES.values()):
        for statuses in few:
            yield dict(zip(names, values)), statuses
    for last_proven in ("found", "none"):
        for statuses in itertools.product(STATUSES, repeat=len(verdict.CHECK_ORDER)):
            yield {"last_proven": last_proven}, dict(zip(verdict.CHECK_ORDER, statuses))


def faulty(n, statuses):
    """Written apart from the table: anything short of every stage good and every check passing (or not_checked
    where section 4 allows it)."""
    if n["interrupted"] is not False or n["box"] != "ok" or n["last_proven"] not in ("found", "none"):
        return True
    if n["arrival"] != "finished" or n["download"] != "ok" or n["bench"] != "ok":
        return True
    allowed = {"photos_open"}                                          # not built yet
    if not n["photo_list"]:                                            # a backup older than the photo check
        allowed.add("photo_files")
    if n["last_proven"] == "none":                                     # nothing to compare with yet
        allowed.add("looks_like_last_proven")
    return any(s != "pass" and not (s == "not_checked" and c in allowed) for c, s in statuses.items())


class Every(unittest.TestCase):
    def test_every_combination(self):
        count = 0
        for stages, statuses in combinations():
            for photo_list, fails_too, replay in CONTEXT:
                n = night({c: s for c, s in statuses.items()}, **stages, photo_list=photo_list,
                          last_proven_fails_too=fails_too, replay_unfinished=replay)
                rows = verdict.matching(n)
                if len(rows) != 1:
                    self.fail(f"{len(rows)} rows for {n}: {rows}")
                if faulty(n, statuses) and rows[0][0] == "recoverable":
                    self.fail(f"recoverable with a fault: {n}")
                if not faulty(n, statuses) and rows[0] != ("recoverable", "ok"):
                    self.fail(f"not recoverable without a fault: {n} gives {rows}")
                count += 1
        self.assertEqual(count, (3840 * 3 + 2 * 5 ** 6) * 8)


if __name__ == "__main__":
    unittest.main()
