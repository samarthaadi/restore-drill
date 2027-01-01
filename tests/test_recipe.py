"""Slice 4: the recipe, a closed list of steps, used by the bench and the live restore alike; and the photo files."""
import copy
import hashlib
import os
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


if __name__ == "__main__":
    unittest.main()
