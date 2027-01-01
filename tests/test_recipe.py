"""Slice 4: the recipe, a closed list of steps, used by the bench and the live restore alike; and the photo files."""
import base64
import copy
import hashlib
import os
import re
import shutil
import tarfile
import unittest
from unittest import mock

from app import backup
from common import pg, recipe, settings
from tests import helpers

DEFAULT = helpers.DEFAULT_RECIPE


def steps(*types):
    return {**DEFAULT, "steps": [{"type": t} for t in types]}


class Validate(unittest.TestCase):
    def refused(self, r):
        with self.assertRaises(recipe.RecipeRefused, msg=r):
            recipe.validate(r, {})

    def test_the_default_is_the_contracts(self):
        self.assertEqual(recipe.DEFAULT, DEFAULT)
        recipe.validate(copy.deepcopy(recipe.DEFAULT), {})

    def test_other_origins(self):
        for origin in ("agent", "person"):
            recipe.validate({**DEFAULT, "origin": origin}, {})

    def test_an_unknown_step(self):
        for extra in ({"type": "shell", "command": "rm -rf /"}, {"type": "drop_db"}, {"type": "RESTORE_DB"},
                      {"type": "rewrite_prefix", "table": "attachment", "column": "reference",    # not before slice 9
                       "from": "/home/sprite/memos-data/", "to": ""}):
            with self.subTest(extra):
                self.refused({**DEFAULT, "steps": DEFAULT["steps"] + [extra]})

    def test_a_missing_step(self):
        for r in (steps("restore_db"), steps("unpack_files"), steps()):
            self.refused(r)

    def test_the_wrong_order(self):
        for r in (steps("unpack_files", "restore_db"), steps("restore_db", "restore_db", "unpack_files"),
                  steps("restore_db", "unpack_files", "unpack_files")):
            self.refused(r)

    def test_odd_shapes(self):
        for r in (None, "default", [], {}, {**DEFAULT, "format": 2}, {**DEFAULT, "postgres_major": 16},
                  {**DEFAULT, "origin": "model"}, {**DEFAULT, "steps": "restore_db"}, {**DEFAULT, "steps": None},
                  {**DEFAULT, "steps": ["restore_db", "unpack_files"]},
                  {**DEFAULT, "steps": [{"type": "restore_db", "into": "memos"}, {"type": "unpack_files"}]},
                  {k: v for k, v in DEFAULT.items() if k != "steps"}):
            with self.subTest(r):
                self.refused(r)


def rewrite(db, data_dir):
    """Photo references as on demo-app: the full path into the live folder."""
    helpers.sql(f"UPDATE attachment SET reference = '{data_dir}/assets/' || substring(reference from '[^/]+$')", db)


class Backup(unittest.TestCase):
    """A real backup of the seeded Memos, whose references point into a live folder elsewhere."""

    def setUp(self):
        db, self.live = helpers.memos_db(self)
        rewrite(db, self.live)
        helpers.use(self, {"RD_MEMOS_DATA": self.live, "RD_MEMOS": os.environ["RD_TEST_MEMOS"]})
        self.work = helpers.workdir(self)
        self.manifest = backup.make(self.work, db)
        helpers.sql(f"DROP DATABASE {db} WITH (FORCE)")
        self.dump, self.files = os.path.join(self.work, "memos.dump"), os.path.join(self.work, "files.tar.gz")
        self.db, self.data = helpers.fresh_db(self), os.path.join(helpers.workdir(self), "elsewhere", "data")

    def run_recipe(self, r=DEFAULT):
        done = []
        recipe.run(r, self.db, self.dump, self.files, self.data, lambda step, *rest: done.append(step))
        return done


class Run(Backup):
    def test_restores_and_unpacks(self):
        self.assertEqual(self.run_recipe(), ["restore_db", "unpack_files"])        # on_step, in order
        self.assertEqual(int(helpers.sql("SELECT count(*) FROM memo", self.db)), self.manifest["tables"]["memo"]["rows"])
        self.assertEqual(sorted(os.listdir(os.path.join(self.data, "assets"))),
                         sorted(os.listdir(os.path.join(self.live, "assets"))))

    def test_unpacks_into_the_machines_own_folder_only(self):
        before = sorted(os.listdir(os.path.join(self.live, "assets")))
        shutil.rmtree(os.path.join(self.live, "assets"))
        os.makedirs(os.path.join(self.live, "assets"))
        self.run_recipe()
        self.assertEqual(os.listdir(os.path.join(self.live, "assets")), [])       # never where the references point
        self.assertEqual(sorted(os.listdir(os.path.join(self.data, "assets"))), before)

    def test_a_broken_dump(self):
        os.truncate(self.dump, os.path.getsize(self.dump) // 2)
        with self.assertRaises(pg.PgError):
            self.run_recipe()

    def test_a_refused_recipe_does_nothing(self):
        with self.assertRaises(recipe.RecipeRefused):
            self.run_recipe(steps("unpack_files", "restore_db"))
        self.assertEqual(helpers.sql("SELECT count(*) FROM pg_tables WHERE schemaname = 'public'", self.db).strip(), "0")
        self.assertFalse(os.path.exists(self.data))

    def test_the_bench_uses_it(self):
        from bench import attempt
        files = helpers.workdir(self)
        for name in ("memos.dump", "files.tar.gz"):
            shutil.copy(os.path.join(self.work, name), files)
        helpers.use(self, {"RD_BENCH_FILES": files, "RD_BENCH_HOME": helpers.workdir(self)})
        with mock.patch.object(recipe, "run", wraps=recipe.run) as ran:
            answer = attempt.run(self.manifest, {**DEFAULT, "origin": "person"})
        self.addCleanup(helpers.sql, f"DROP DATABASE IF EXISTS {attempt.db_name(answer['data_dir'])} WITH (FORCE)")
        self.assertEqual(ran.call_count, 1)
        self.assertEqual(ran.call_args.args[0]["origin"], "person")
        self.assertEqual(ran.call_args.args[4], answer["data_dir"])


class Photos(Backup):
    def setUp(self):
        super().setUp()
        self.run_recipe()
        self.photos = self.manifest["photos"]

    def check(self, photos=None):
        found = recipe.check_files(self.db, self.data, self.photos if photos is None else photos)
        self.assertEqual(set(found), {"id", "label", "status", "detail", "expected", "actual"})
        self.assertEqual(found["id"], "photo_files")
        self.assertNotIn(self.data, found["detail"])
        return found

    def asset(self, n=0):
        folder = os.path.join(self.data, "assets")
        return os.path.join(folder, sorted(os.listdir(folder))[n])

    def test_the_list(self):
        rows = pg.photos(lambda sql: pg.psql(pg.env(self.db, "memos"), sql))
        listed = recipe.photo_list(rows, self.data)           # the restored copy's own folder, not the references'
        self.assertEqual(sorted(listed, key=lambda p: p["id"]), sorted(self.photos, key=lambda p: p["id"]))
        uids = helpers.sql("SELECT uid FROM attachment WHERE type LIKE 'image/%' ORDER BY uid", self.db).split()
        self.assertEqual(sorted(p["id"] for p in listed), uids)
        for p in listed:
            self.assertEqual(set(p), {"id", "bytes", "sha256"})

    def test_all_there(self):
        found = self.check()
        self.assertEqual((found["status"], found["expected"], found["actual"]), ("pass", 3, 3))

    def test_one_missing(self):
        os.unlink(self.asset(1))
        found = self.check()
        self.assertEqual((found["status"], found["expected"], found["actual"]), ("fail", 3, 2))

    def test_one_cut_short(self):
        os.truncate(self.asset(0), 10)
        self.assertEqual((self.check()["status"], self.check()["actual"]), ("fail", 2))

    def test_the_same_size_but_other_bytes(self):
        path = self.asset(2)
        with open(path, "rb") as f:
            data = f.read()
        with open(path, "wb") as f:
            f.write(bytes([data[0] ^ 1]) + data[1:])
        self.assertEqual(self.check()["status"], "fail")

    def test_an_id_the_database_does_not_have(self):
        other = {"id": "notInTheDatabase1234", "bytes": 5, "sha256": hashlib.sha256(b"hello").hexdigest()}
        found = self.check(self.photos + [other])
        self.assertEqual((found["status"], found["expected"], found["actual"]), ("fail", 4, 3))

    def test_a_photo_that_was_missing_at_backup_time(self):
        missing = [{**self.photos[0], "bytes": None, "sha256": None}] + self.photos[1:]
        found = self.check(missing)
        self.assertEqual((found["status"], found["expected"], found["actual"]), ("fail", 3, 2))
        self.assertIn("missing", found["detail"])

    def test_an_empty_list(self):
        found = self.check([])
        self.assertEqual((found["status"], found["expected"], found["actual"]), ("pass", 0, 0))

    def test_the_database_cannot_be_asked(self):
        found = recipe.check_files("rd_not_there", self.data, self.photos)
        self.assertEqual(found["status"], "error")            # no result is the drill's fault, never a pass


class Archive(Backup):
    def test_an_archive_without_assets(self):
        with tarfile.open(self.files, "w:gz"):
            pass
        self.run_recipe()
        self.assertEqual(recipe.check_files(self.db, self.data, self.manifest["photos"])["status"], "fail")


class PathTemplates(unittest.TestCase):
    """Memos's path template is a setting. Measured with the real Memos: the reference is the data folder, then the
    template, e.g. <data>/assets/2027/01/1798795209_p.png, <data>/assets/assets/p.png, <data>/photos/p.png."""

    def setUp(self):
        from common import memos
        helpers.postgres(self)
        self.live_db, self.live = helpers.fresh_db(self), os.path.join(helpers.workdir(self), "memos-data")
        with mock.patch.object(settings, "MEMOS", os.environ["RD_TEST_MEMOS"]):
            copy = memos.start(self.live_db, self.live, helpers.free_port())
        try:
            helpers.memos_call(copy.url, "POST", "/api/users", {"username": "owner", "password": "pw-templates1",
                                                                "displayName": "Owner"})
            token = hashlib.sha256(helpers.TOKEN.encode()).hexdigest()
            helpers.sql("INSERT INTO user_setting (user_id, key, value) VALUES (1, 'PERSONAL_ACCESS_TOKENS', "
                        f"'{{\"tokens\": [{{\"tokenId\": \"t\", \"tokenHash\": \"{token}\", \"description\": \"t\"}}]}}')",
                        self.live_db)
            for n, template in enumerate(("assets/{timestamp}_{uuid}_{filename}", "assets/{year}/{month}/{filename}",
                                          "assets/assets/{filename}", "photos/{filename}")):
                helpers.memos_call(copy.url, "PATCH", "/api/instance/settings/STORAGE", {
                    "name": "instance/settings/STORAGE",
                    "storageSetting": {"storageType": "LOCAL", "filepathTemplate": template}})
                helpers.memos_call(copy.url, "POST", "/api/attachments", {
                    "filename": f"photo-{n}.png", "type": "image/png",
                    "content": base64.b64encode(helpers.png(n)).decode()})
        finally:
            memos.stop(copy)
        helpers.use(self, {"RD_MEMOS_DATA": self.live, "RD_MEMOS": os.environ["RD_TEST_MEMOS"]})
        self.work = helpers.workdir(self)
        self.manifest = backup.make(self.work, self.live_db)
        self.db, self.data = helpers.fresh_db(self), os.path.join(helpers.workdir(self), "restored")
        recipe.run(DEFAULT, self.db, os.path.join(self.work, "memos.dump"), os.path.join(self.work, "files.tar.gz"),
                   self.data, lambda *a: None)

    def reference(self, n):
        return helpers.sql(f"SELECT reference FROM attachment WHERE filename = 'photo-{n}.png'", self.live_db).strip()

    def test_as_memos_stores_them(self):
        self.assertRegex(self.reference(0), "^" + re.escape(self.live) + r"/assets/\d+_[0-9a-f-]{36}_photo-0\.png$")
        self.assertRegex(self.reference(1), "^" + re.escape(self.live) + r"/assets/\d{4}/\d\d/photo-1\.png$")
        self.assertTrue(self.reference(2).endswith("/memos-data/assets/assets/photo-2.png"), self.reference(2))
        self.assertTrue(self.reference(3).endswith("/memos-data/photos/photo-3.png"), self.reference(3))

    def test_in_subfolders(self):
        listed = {p["id"]: p for p in self.manifest["photos"]}
        uid = lambda n: helpers.sql(f"SELECT uid FROM attachment WHERE filename = 'photo-{n}.png'", self.live_db).strip()
        for n in range(3):                                          # everything under assets/ is in the backup
            self.assertIsNotNone(listed[uid(n)]["sha256"], n)
        self.assertIsNone(listed[uid(3)]["sha256"])                 # outside assets/: not in the backup, missing
        found = recipe.check_files(self.db, self.data, self.manifest["photos"])
        self.assertEqual((found["status"], found["expected"], found["actual"]), ("fail", 4, 3), found)
        without = [p for p in self.manifest["photos"] if p["id"] != uid(3)]
        self.assertEqual(recipe.check_files(self.db, self.data, without)["status"], "pass")

    def test_nothing_outside_the_folder(self):
        [photo] = [p for p in self.manifest["photos"] if p["sha256"]][:1]
        with open(os.path.join(self.data, "assets", "outside.png"), "wb") as f:   # the right bytes, in the wrong place
            f.write(b"x")
        for reference in ("/x/assets/../assets/outside.png", "/x/assets/a/../../outside.png", "assets/../outside.png",
                          "/etc/passwd", "/x/assets/", "/x/assets//etc/passwd"):
            with self.subTest(reference):
                helpers.sql(f"UPDATE attachment SET reference = '{reference}' WHERE uid = '{photo['id']}'", self.db)
                found = recipe.check_files(self.db, self.data, [photo])
                self.assertEqual(found["status"], "fail")
                self.assertIn("1 missing", found["detail"])
        self.assertEqual(recipe.photo_list({photo["id"]: "/x/assets/../assets/outside.png"}, self.data),
                         [{"id": photo["id"], "bytes": None, "sha256": None}])


if __name__ == "__main__":
    unittest.main()
