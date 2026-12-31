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
from contextlib import redirect_stdout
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

    def send(self, change_dump=None):
        if change_dump:
            change_dump(os.path.join(self.work, "memos.dump"))
        backup.send(self.work, self.manifest)

    def drill(self):
        with mock.patch.object(settings, "now", return_value=self.now), redirect_stdout(io.StringIO()) as out:
            code = night.main(["--kind", "manual"])
        self.lines = out.getvalue().splitlines()
        return code

    def runs(self):
        folder = os.path.join(settings.BASE, "runs")
        runs = []
        for name in sorted(os.listdir(folder)):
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
        self.assertEqual(run["headline"], "Broken. The backup changed after it was made.")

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

        def attempt():
            tries.append(1)
            if len(tries) == 1:
                raise night.bench_client.BenchError("no answer")
            return original()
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

    def test_last_proven_unreadable(self):
        good = {"backup_id": "2026-12-31T020003Z", "taken_at": "2026-12-31T02:00:03Z"}
        for odd in ("x", None, [], {}, {"backup_id": good["backup_id"]}, {"taken_at": good["taken_at"]},
                    {**good, "backup_id": "yesterday"}, {**good, "taken_at": 5}, {**good, "taken_at": "2026-12-31"},
                    {**good, "backup_id": None}):
            with self.subTest(odd):
                ledger.save({"format": 1, "run_id": "2026-12-31T050002Z", "kind": "nightly", "state": "done",
                             "verdict": "recoverable", "reason": "ok", "last_proven": odd})
                self.assertEqual(self.drill(), 1)
                run = self.runs()[-1]
                self.assertEqual((run["state"], run["verdict"], run["reason"]),
                                 ("done", "not_tested", "last_proven_unreadable"), self.lines)
                for name in os.listdir(os.path.join(settings.BASE, "runs")):
                    if name != "2026-12-31T050002Z.json":
                        os.remove(os.path.join(settings.BASE, "runs", name))

    def test_last_proven_found(self):
        good = {"backup_id": "2026-12-31T020003Z", "taken_at": "2026-12-31T02:00:03Z", "tried_tonight": True}
        ledger.save({"format": 1, "run_id": "2026-12-31T050002Z", "kind": "nightly", "state": "done",
                     "verdict": "recoverable", "reason": "ok", "last_proven": good})
        self.drill()
        self.assertEqual(self.runs()[-1]["verdict"], "recoverable", self.lines)

    def test_last_proven_unreadable_names_its_record(self):
        ledger.save({"format": 1, "run_id": "2026-12-31T050002Z", "kind": "nightly", "state": "done",
                     "verdict": "recoverable", "reason": "ok", "last_proven": {"backup_id": "x"}})
        self.drill()
        self.assertIn("2026-12-31T050002Z", "\n".join(self.lines))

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

    def test_a_crash_is_recorded(self):
        with mock.patch.object(night.box, "backups", side_effect=RuntimeError("boom")), self.assertRaises(RuntimeError):
            self.drill()
        [run] = self.runs()
        self.assertEqual((run["state"], run["verdict"], run["reason"]), ("done", "not_tested", "interrupted"))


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
