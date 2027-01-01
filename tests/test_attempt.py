import hashlib
import io
import json
import os
import shutil
import socket
import subprocess
import tarfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

from app import backup
from bench import attempt
from common import memos, pg, settings
from tests import helpers


def sha(data):
    return hashlib.sha256(data).hexdigest()


class Files(unittest.TestCase):
    def setUp(self):
        env = helpers.clean_bench(self)
        env["RD_BENCH_FILES"] = self.files = os.path.join(helpers.workdir(self), "incoming")
        self.bench = helpers.Service(self, env)
        self.bench.start()

    def put(self, name, data, headers=None):
        return helpers.request("PUT", f"{self.bench.url}/files/{name}", data=data,
                               headers={"X-Sha256": sha(data)} if headers is None else headers)

    def kept(self):
        return sorted(os.listdir(self.files)) if os.path.isdir(self.files) else []

    def test_right_hash(self):
        for name in ("memos.dump", "files.tar.gz", "manifest.json"):
            status, body = self.put(name, name.encode() * 100)
            self.assertEqual(status, 201)
            self.assertEqual(json.loads(body), {"bytes": len(name) * 100, "sha256": sha(name.encode() * 100)})
        self.assertEqual(self.kept(), ["files.tar.gz", "manifest.json", "memos.dump"])
        with open(os.path.join(self.files, "memos.dump"), "rb") as f:
            self.assertEqual(f.read(), b"memos.dump" * 100)

    def test_wrong_hash(self):
        self.assertEqual(self.put("memos.dump", b"bytes", {"X-Sha256": sha(b"other")})[0], 422)
        self.assertEqual(self.kept(), [])

    def test_unknown_name(self):
        for name in ("other.txt", "..%2Fmemos.dump", "memos.dump.part", ""):
            self.assertEqual(self.put(name, b"x")[0], 404, name)
        self.assertEqual(self.kept(), [])

    def test_no_hash(self):
        self.assertEqual(self.put("memos.dump", b"bytes", {})[0], 400)
        self.assertEqual(self.kept(), [])

    def test_empty_file(self):
        self.assertEqual(self.put("files.tar.gz", b"")[0], 201)

    def test_a_wrong_hash_keeps_the_good_file(self):
        self.put("memos.dump", b"good")
        self.assertEqual(self.put("memos.dump", b"bad", {"X-Sha256": sha(b"good")})[0], 422)
        with open(os.path.join(self.files, "memos.dump"), "rb") as f:
            self.assertEqual(f.read(), b"good")

    def test_cut_off_upload(self):
        port = int(self.bench.url.rsplit(":", 1)[1])
        with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
            s.sendall(f"PUT /files/memos.dump HTTP/1.1\r\nHost: x\r\nX-Sha256: {sha(b'x' * 100)}\r\n"
                      "Content-Length: 100\r\n\r\n".encode() + b"x" * 10)
            s.shutdown(socket.SHUT_WR)
            s.recv(1000)
        self.assertEqual(self.kept(), [])
        self.assertEqual(helpers.get(self.bench.url + "/health")[0], 200)      # still answering

    def test_from_the_internet(self):
        status, _ = self.put("memos.dump", b"x", {"X-Sha256": sha(b"x"), "x-sprite-public-internet": "1"})
        self.assertEqual(status, 403)
        self.assertEqual(self.kept(), [])


class Start(unittest.TestCase):
    """Starting attempts, with stand-in Postgres tools whose restore takes as long as the file "slow" says."""

    def setUp(self):
        self.env = helpers.clean_bench(self)
        self.env["RD_BENCH_FILES"] = os.path.join(helpers.workdir(self), "incoming")
        self.env["RD_SPRITE_ENV"] = "true"
        self.slow = os.path.join(helpers.workdir(self), "slow")
        with open(self.slow, "w") as f:
            f.write("0")
        helpers.fake(self.env["RD_PG_BIN"], "psql", "cat > /dev/null")              # every SQL works
        helpers.fake(self.env["RD_PG_BIN"], "pg_restore", f'sleep "$(cat {self.slow})"; exit 1')
        self.bench = helpers.Service(self, self.env)
        self.bench.start()

    def send_all(self):
        for name in ("memos.dump", "files.tar.gz", "manifest.json"):
            data = b"{}" if name == "manifest.json" else b"x"
            self.assertEqual(helpers.request("PUT", f"{self.bench.url}/files/{name}", data=data,
                                             headers={"X-Sha256": sha(data)})[0], 201)

    def start(self, body=b"{}"):
        status, answer = helpers.request("POST", self.bench.url + "/attempts", data=body,
                                         headers={"Content-Type": "application/json"})
        return status, json.loads(answer) if status == 202 else answer

    def wait(self, attempt_id):
        for _ in range(200):
            status, body = helpers.get(f"{self.bench.url}/attempts/{attempt_id}")
            self.assertEqual(status, 200)
            answer = json.loads(body)
            if answer["state"] != "running":
                return answer
            time.sleep(0.05)
        self.fail("the attempt did not finish")

    def test_start(self):
        self.send_all()
        status, answer = self.start()
        self.assertEqual((status, answer), (202, {"attempt_id": "a1"}))
        self.assertIn(self.wait("a1")["state"], ("done", "error"))
        self.assertEqual(self.start()[1], {"attempt_id": "a2"})

    def test_one_at_a_time(self):
        self.send_all()
        with open(self.slow, "w") as f:
            f.write("1")
        self.assertEqual(self.start()[0], 202)
        self.assertEqual(self.start()[0], 409)
        self.assertEqual(helpers.request("PUT", f"{self.bench.url}/files/memos.dump", data=b"y",
                                         headers={"X-Sha256": sha(b"y")})[0], 409)      # not while it reads them
        self.wait("a1")
        self.assertEqual(self.start()[0], 202)

    def test_an_attempt_that_starts_while_a_file_arrives(self):
        self.send_all()
        with open(self.slow, "w") as f:
            f.write("2")
        port = int(self.bench.url.rsplit(":", 1)[1])
        with socket.create_connection(("127.0.0.1", port), timeout=10) as s:
            s.sendall(f"PUT /files/memos.dump HTTP/1.1\r\nHost: x\r\nX-Sha256: {sha(b'y' * 100)}\r\n"
                      "Content-Length: 100\r\n\r\n".encode() + b"y" * 50)
            time.sleep(0.2)                                          # the bench is reading the body
            self.assertEqual(self.start()[0], 202)
            s.sendall(b"y" * 50)
            answer = b""
            while chunk := s.recv(1000):
                answer += chunk
        head, _, body = answer.partition(b"\r\n\r\n")
        self.assertTrue(head.startswith(b"HTTP/1.0 409 ") or head.startswith(b"HTTP/1.1 409 "), answer)
        self.assertIn(f"Content-Length: {len(body)}".encode(), head)            # a whole answer, then a clean close
        files = self.env["RD_BENCH_FILES"]
        with open(os.path.join(files, "memos.dump"), "rb") as f:
            self.assertEqual(f.read(), b"x")                         # the attempt's file is still there
        self.assertEqual([n for n in os.listdir(files) if n.startswith(".part-")], [])
        self.assertEqual(helpers.get(self.bench.url + "/health")[0], 200)
        self.assertEqual(helpers.get(self.bench.url + "/attempts/a1")[0], 200)

    def test_at_the_same_moment(self):
        self.send_all()
        with open(self.slow, "w") as f:
            f.write("1")
        with ThreadPoolExecutor(8) as pool:
            statuses = list(pool.map(lambda _: self.start()[0], range(8)))
        self.assertEqual(sorted(statuses), [202] + [409] * 7)

    def test_a_file_missing(self):
        for name in ("memos.dump", "files.tar.gz"):
            data = b"x"
            helpers.request("PUT", f"{self.bench.url}/files/{name}", data=data, headers={"X-Sha256": sha(data)})
        self.assertEqual(self.start()[0], 409)

    def test_odd_bodies(self):
        self.send_all()
        for body in (b"", b"not json", b"[]", b'"x"'):
            self.assertEqual(self.start(body)[0], 400, body)

    def test_unknown_attempt(self):
        self.assertEqual(helpers.get(self.bench.url + "/attempts/a9")[0], 404)


class Backup(unittest.TestCase):
    """attempt.run with the real Postgres, on a real backup of the seeded Memos."""

    def setUp(self):
        self.db, self.data = helpers.memos_db(self)
        root = helpers.workdir(self)
        self.files, self.home = os.path.join(root, "incoming"), os.path.join(root, "home")
        os.makedirs(self.files)
        os.makedirs(self.home)
        helpers.use(self, {"RD_MEMOS_DATA": self.data, "RD_MEMOS": os.environ["RD_TEST_MEMOS"],
                           "RD_BENCH_FILES": self.files, "RD_BENCH_HOME": self.home,
                           "RD_BENCH_MEMOS_PORT": str(helpers.free_port())})
        self.manifest = backup.make(self.files, self.db)
        settings.write_json(os.path.join(self.files, "manifest.json"), self.manifest)

    def run_attempt(self, manifest=None):
        answer = attempt.run(manifest or self.manifest)
        self.addCleanup(helpers.sql, f"DROP DATABASE IF EXISTS {attempt.db_name(answer['data_dir'])} WITH (FORCE)")
        return answer

    def statuses(self, answer):
        return {c["id"]: c["status"] for c in answer["checks"]}


class Run(Backup):
    def test_good_backup(self):
        answer = self.run_attempt()
        self.assertEqual(answer["state"], "done")
        self.assertEqual([c["id"] for c in answer["checks"]],
                         ["restores", "counts", "app_opens", "photo_files", "photos_open"])
        self.assertEqual(self.statuses(answer), {"restores": "pass", "counts": "pass", "app_opens": "pass",   # slice 8
                                                 "photo_files": "pass", "photos_open": "not_checked"})   # slice 4
        for check in answer["checks"]:
            self.assertEqual(set(check), {"id", "label", "status", "detail", "expected", "actual"})
        self.assertEqual(answer["profile"]["tables"], self.manifest["tables"])
        self.assertEqual(answer["profile"]["facts"], self.manifest["facts"])
        self.assertEqual(set(answer["timings"]), {"restore_db_s", "unpack_files_s", "checks_s"})
        self.assertEqual(answer["checks"][1]["detail"], "13 of 13 tables match")
        self.assertEqual(answer["usual_check"], {"list_exit": 0})
        self.assertTrue(os.path.basename(answer["data_dir"]).startswith("restored-"))
        self.assertEqual(sorted(os.listdir(os.path.join(answer["data_dir"], "assets"))),
                         sorted(os.listdir(os.path.join(self.data, "assets"))))

    def test_the_time_of_the_checks_includes_the_app(self):
        # slices 8 and 11: the page draws and replays "checks" as the time it really took
        def slow(*args, real=memos.start):
            time.sleep(1.5)
            return real(*args)
        with mock.patch.object(memos, "start", slow):
            answer = self.run_attempt()
        self.assertEqual(self.statuses(answer)["app_opens"], "pass")
        self.assertGreaterEqual(answer["timings"]["checks_s"], 1.5)

    def test_nothing_private_in_the_answer(self):
        text = json.dumps(self.run_attempt())
        self.assertNotIn(helpers.SECRET_WORD, text)
        self.assertNotIn("note 1", text)

    def test_empty_app(self):
        # an emptied app matches its own manifest: counts can't catch it (slice 3 can)
        helpers.sql("DELETE FROM memo_relation; DELETE FROM memo; DELETE FROM attachment;", self.db)
        self.manifest = backup.make(self.files, self.db)
        self.assertEqual(self.statuses(self.run_attempt())["counts"], "pass")

    def test_each_attempt_in_its_own_places(self):
        first, second = self.run_attempt(), self.run_attempt()
        self.assertNotEqual(first["data_dir"], second["data_dir"])
        self.assertEqual(self.statuses(second)["restores"], "pass")


class PhotoFiles(Backup):
    """Slice 4: every photo in the manifest's list is in the restored folder, whole and unchanged."""

    def repack(self, change):
        """files.tar.gz again, with CHANGE(folder) applied to a copy of the photos first."""
        folder = os.path.join(helpers.workdir(self), "data")
        shutil.copytree(os.path.join(self.data, "assets"), os.path.join(folder, "assets"))
        change(os.path.join(folder, "assets"))
        with tarfile.open(os.path.join(self.files, "files.tar.gz"), "w:gz") as tar:
            tar.add(os.path.join(folder, "assets"), arcname="assets")

    def photo_files(self, manifest=None):
        [found] = [c for c in self.run_attempt(manifest)["checks"] if c["id"] == "photo_files"]
        return found

    def test_all_there(self):
        found = self.photo_files()
        self.assertEqual((found["status"], found["expected"], found["actual"]), ("pass", 3, 3))

    def test_one_missing(self):
        self.repack(lambda assets: os.unlink(os.path.join(assets, sorted(os.listdir(assets))[0])))
        found = self.photo_files()
        self.assertEqual((found["status"], found["expected"], found["actual"]), ("fail", 3, 2))

    def test_one_cut_short(self):
        self.repack(lambda assets: os.truncate(os.path.join(assets, sorted(os.listdir(assets))[1]), 20))
        self.assertEqual(self.photo_files()["status"], "fail")

    def test_an_empty_list(self):
        self.assertEqual(self.photo_files({**self.manifest, "photos": []})["status"], "pass")

    def test_no_list_at_all(self):
        old = {k: v for k, v in self.manifest.items() if k != "photos"}      # every backup before slice 4
        found = self.photo_files(old)
        self.assertEqual((found["status"], found["detail"]), ("not_checked", "this backup is older than the photo check"))

    def test_nothing_private(self):
        self.repack(lambda assets: os.unlink(os.path.join(assets, sorted(os.listdir(assets))[0])))
        text = json.dumps(self.photo_files())
        self.assertNotIn(self.home, text)
        self.assertNotIn("photo-", text)                      # no file names


class Recipe(unittest.TestCase):
    """Slice 4: POST /attempts carries the recipe; one that isn't allowed is refused before anything is done."""

    setUp, send_all, start, wait = Start.setUp, Start.send_all, Start.start, Start.wait      # not Start's tests again

    def test_the_default_and_others(self):
        self.send_all()
        self.assertEqual(self.start(json.dumps({"recipe": helpers.DEFAULT_RECIPE, "keep_open": False}).encode())[0], 202)
        self.wait("a1")
        person = {**helpers.DEFAULT_RECIPE, "origin": "person"}
        self.assertEqual(self.start(json.dumps({"recipe": person, "keep_open": False}).encode())[0], 202)

    def test_refused(self):
        self.send_all()
        for r in ({**helpers.DEFAULT_RECIPE, "steps": [{"type": "unpack_files"}, {"type": "restore_db"}]},
                  {**helpers.DEFAULT_RECIPE, "steps": helpers.DEFAULT_RECIPE["steps"] + [{"type": "shell"}]},
                  "default", None):
            with self.subTest(r):
                self.assertEqual(self.start(json.dumps({"recipe": r, "keep_open": False}).encode())[0], 400)
        self.assertEqual(helpers.get(self.bench.url + "/attempts/a1")[0], 404)      # nothing was started


class Counts(unittest.TestCase):
    def setUp(self):
        self.tables = {"memo": {"rows": 240, "columns": {}}, "user": {"rows": 1, "columns": {}}}

    def counts(self, tables):
        return attempt.check_counts(self.tables, {"tables": tables})

    def test_same(self):
        found = self.counts({"memo": {"rows": 240}, "user": {"rows": 1}})
        self.assertEqual((found["status"], found["detail"]), ("pass", "2 of 2 tables match"))

    def test_one_row_fewer(self):
        found = self.counts({"memo": {"rows": 241}, "user": {"rows": 1}})
        self.assertEqual(found["status"], "fail")
        self.assertIn("memo: 240 rows, expected 241", found["detail"])

    def test_missing_table(self):
        found = self.counts({"memo": {"rows": 240}, "user": {"rows": 1}, "attachment": {"rows": 0}})
        self.assertEqual(found["status"], "fail")
        self.assertIn("attachment: missing", found["detail"])

    def test_a_table_the_manifest_does_not_know(self):
        found = self.counts({"memo": {"rows": 240}})
        self.assertEqual(found["status"], "fail")
        self.assertIn("user: not in the manifest", found["detail"])

    def test_odd_manifest(self):
        # The agent checks the manifest first, so this means the drill went wrong: error, never pass or fail
        for tables in (None, "x", {"memo": 240}, {"memo": {"rows": "240"}}, {"memo": {"rows": True}}, {"memo": {}}):
            self.assertEqual(self.counts(tables)["status"], "error", tables)


class Damaged(Backup):
    def damage(self, name, change):
        path = os.path.join(self.files, name)
        with open(path, "rb") as f:
            data = f.read()
        with open(path, "wb") as f:
            f.write(change(data))

    def assert_restore_fails(self, words=None):
        answer = self.run_attempt()
        self.assertEqual(answer["state"], "done")
        restores = answer["checks"][0]
        self.assertEqual((restores["id"], restores["status"]), ("restores", "fail"))
        if words:
            self.assertIn(words, restores["detail"])
        self.assertEqual({c["id"]: c["status"] for c in answer["checks"][1:]},
                         {"counts": "not_checked", "app_opens": "not_checked", "photo_files": "not_checked",
                          "photos_open": "not_checked"})
        self.assertNotIn(helpers.SECRET_WORD, json.dumps(answer))
        return answer

    def test_cut_in_half(self):
        self.damage("memos.dump", lambda d: d[:len(d) // 2])
        answer = self.assert_restore_fails("could not read from input file: end of file")
        self.assertIsNone(answer["profile"])               # no check counts anything from a failed restore
        self.assertEqual(answer["usual_check"], {"list_exit": 1})       # here the cut hit the table of contents

    def test_cut_where_the_quick_look_does_not_notice(self):
        helpers.sql("INSERT INTO memo (uid, creator_id, content, visibility) SELECT 'more-' || g, 1, 'Note ' || "
                    "md5(g::text), 'PRIVATE' FROM generate_series(1, 230) g", self.db)
        self.manifest = backup.make(self.files, self.db)
        self.damage("memos.dump", lambda d: d[:len(d) * 9 // 10])
        answer = self.assert_restore_fails("could not read from input file: end of file")
        self.assertEqual(answer["usual_check"], {"list_exit": 0})
        self.assertEqual(answer["arrived"], {"memo": 0})                # only to show: the restore decided already
        self.assertIsNone(answer["profile"])

    def test_the_quick_look_cannot_run(self):
        with mock.patch.object(pg, "list_exit", side_effect=pg.PgError("pg_restore could not be run")):
            answer = self.run_attempt()
        self.assertEqual(answer["usual_check"], {"list_exit": None})
        self.assertEqual(self.statuses(answer)["restores"], "pass")     # it is no check of ours

    def test_not_a_dump(self):
        self.damage("memos.dump", lambda d: b"PGDMP? no, " + helpers.SECRET_WORD.encode() * 10)
        self.assert_restore_fails()

    def test_empty_dump(self):
        self.damage("memos.dump", lambda d: b"")
        self.assert_restore_fails()

    def test_damaged_in_the_middle(self):
        self.damage("memos.dump", lambda d: d[:len(d) // 2] + bytes(b ^ 0xFF for b in d[len(d) // 2:][:64])
                    + d[len(d) // 2 + 64:])
        self.assert_restore_fails()

    def test_a_table_is_missing(self):
        # the dump restores cleanly but lacks a table: the backup's fault, even though facts can't be worked out
        subprocess.run([pg.tool("pg_dump"), "-Fc", "-T", "attachment", "-U", "memos", "-f",
                        os.path.join(self.files, "memos.dump"), self.db], check=True)
        answer = self.run_attempt()
        counts = answer["checks"][1]
        self.assertEqual(self.statuses(answer)["restores"], "pass")
        self.assertEqual(counts["status"], "fail", counts)
        self.assertIn("attachment: missing", counts["detail"])
        self.assertNotIn("attachment", answer["profile"]["tables"])
        self.assertIsNone(answer["profile"]["facts"])

    def test_photo_archive_damaged(self):
        # the database restores, but the photos can't be unpacked: never a pass
        self.damage("files.tar.gz", lambda d: d[:len(d) // 2])
        answer = self.run_attempt()
        self.assertEqual(self.statuses(answer)["restores"], "pass")
        self.assertEqual(self.statuses(answer)["photo_files"], "fail")

    def test_photo_archive_escapes(self):
        # an archive that would write outside the photo folder is refused
        path = os.path.join(self.files, "files.tar.gz")
        with tarfile.open(path, "w:gz") as tar:
            info = tarfile.TarInfo("../../outside.txt")
            info.size = 1
            tar.addfile(info, io.BytesIO(b"x"))
        answer = self.run_attempt()
        self.assertEqual(self.statuses(answer)["photo_files"], "fail")
        self.assertFalse(os.path.exists(os.path.join(self.home, "..", "outside.txt")))


class BenchFault(Backup):
    def assert_error(self, answer, id="restores"):
        statuses = self.statuses(answer)
        self.assertEqual(statuses[id], "error", answer["checks"])
        self.assertNotIn("fail", statuses.values())

    def cut(self):
        path = os.path.join(self.files, "memos.dump")
        with open(path, "r+b") as f:
            f.truncate(os.path.getsize(path) // 2)

    def test_postgres_stopped(self):
        with mock.patch.dict(os.environ, {"PGPORT": "1"}):          # nothing listens there: as if it had stopped
            answer = attempt.run(self.manifest)
        self.assert_error(answer)
        self.assertIn("Postgres", answer["checks"][0]["detail"])

    def test_disk_full(self):
        self.cut()
        helpers.use(self, {"RD_BENCH_MIN_FREE_MB": str(10 ** 12)})    # less free than that: as if the disk were full
        answer = self.run_attempt()
        self.assert_error(answer)
        self.assertIn("disk", answer["checks"][0]["detail"])

    def test_disk_low_but_it_worked(self):
        helpers.use(self, {"RD_BENCH_MIN_FREE_MB": str(10 ** 12)})
        self.assertEqual(self.statuses(self.run_attempt())["restores"], "pass")    # asked only after a problem

    def test_a_cut_dump_is_still_the_backups_fault(self):
        self.cut()
        answer = self.run_attempt()
        self.assertEqual(self.statuses(answer)["restores"], "fail", answer["checks"][0])

    def test_too_slow(self):
        helpers.use(self, {"RD_PG_TIMEOUT_S": "0.001"})
        self.assert_error(attempt.run(self.manifest))

    def test_postgres_stops_after_the_restore(self):
        original = pg.profile

        def stopped(ask):
            with mock.patch.dict(os.environ, {"PGPORT": "1"}):
                return original(ask)
        with mock.patch.object(pg, "profile", stopped):
            answer = self.run_attempt()
        self.assertEqual(self.statuses(answer)["restores"], "pass")
        self.assert_error(answer, "counts")

    def test_disk_full_while_unpacking(self):
        with mock.patch.object(tarfile.TarFile, "extractall", side_effect=OSError(28, "No space left on device")):
            answer = self.run_attempt()
        self.assert_error(answer, "photo_files")

    def test_database_cannot_be_made(self):
        # making the database is the bench's job: only pg_restore may blame the backup
        with mock.patch.object(pg, "create_db", side_effect=pg.PgError('ERROR:  role "memos" does not exist')):
            answer = self.run_attempt()
        self.assert_error(answer)
        self.assertIsNone(answer["profile"])

    def fake_pg_isready(self, body):
        folder = helpers.workdir(self)
        helpers.fake(folder, "pg_isready", f'echo "$@" >> {folder}/args\n' + body)
        patcher = mock.patch.object(settings, "PG_BIN", folder)
        patcher.start()
        self.addCleanup(patcher.stop)
        return os.path.join(folder, "args")

    def test_one_blip_is_not_the_bench(self):
        # Postgres misses one question, then answers: the cut dump is still the backup's fault
        args = self.fake_pg_isready('[ -f "$0.once" ] && exit 0; touch "$0.once"; exit 2')
        self.assertIsNone(attempt.bench_fault("could not read from input file: end of file"))
        with open(args) as f:
            self.assertEqual(len(f.read().splitlines()), 2)

    def test_postgres_really_stopped(self):
        args = self.fake_pg_isready("exit 2")
        self.assertEqual(attempt.bench_fault("anything"), "Postgres does not answer")
        with open(args) as f:
            asked = f.read().splitlines()
        self.assertGreater(len(asked), 1)                          # asked again before blaming the bench

    def test_pg_isready_gives_up_before_we_do(self):
        args = self.fake_pg_isready("exit 0")
        self.assertTrue(pg.ready())
        with open(args) as f:
            words = f.read().split()
        self.assertIn("-t", words)
        self.assertLess(float(words[words.index("-t") + 1]), settings.COMMAND_TIMEOUT_S)

    def test_messages(self):
        for words in ("could not write to file: No space left on device", "connection to server on socket failed",
                      "server closed the connection unexpectedly", "FATAL: terminating connection due to "
                      "administrator command", "ERROR: out of memory"):
            self.assertIsNotNone(attempt.bench_fault(words), words)
        for words in ("could not read from input file: end of file", "unsupported version (63.32) in file header",
                      'invalid input syntax for type integer: (value removed)', ""):
            self.assertIsNone(attempt.bench_fault(words), words)


if __name__ == "__main__":
    unittest.main()
