"""Slice 4: Restore on demo-app, on a real local Memos and Postgres. Everything before the swap works on copies;
only the swap, its undo and ops.demo destroy touch the live database and photo folder.

The restore service keeps all it needs to repair a half-done swap in Postgres and under MEMOS_DATA (.restore/),
so a new start finds it with the settings below and nothing else."""
import contextlib
import fcntl
import hashlib
import io
import json
import os
import secrets
import shlex
import shutil
import subprocess
import sys
import tarfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from unittest import mock

from app import backup, restore_service
from common import box, pg, settings
from ops import demo
from tests import helpers

SWAP_STEPS = ["stop_app", "close_db", "rename_db", "assets_aside", "assets_in", "clear_thumbnails", "start_app",
              "app_opens"]
AFTER = "written after the backup"


class Killed(BaseException):
    """Stands in for a kill: no except Exception catches it."""


class Live(unittest.TestCase):
    """The live app with a backup in the small Box, then a note and a photo added after that backup."""

    def setUp(self):
        self.box = helpers.SmallBox(self)
        self.app = helpers.LiveApp(self)
        self.dir = helpers.workdir(self)
        helpers.use(self, {"RD_BOX_PATIENCE_S": "0.5", "RD_BOX_FIRST_WAIT_S": "0.01", "RD_BOX_LONGEST_WAIT_S": "0.05",
                           "RD_MEMOS_STOP_S": "3", "RD_MEMOS_START_S": "5", "RD_POLL_S": "0.05",
                           "RD_APP_LOCK": os.path.join(self.dir, "app.lock")})
        self.work = helpers.workdir(self)
        self.manifest = backup.make(self.work, self.app.db)
        backup.send(self.work, self.manifest)
        self.backup_photos = sorted(os.listdir(os.path.join(self.app.data, "assets")))
        helpers.sql(f"INSERT INTO memo (uid, creator_id, content, visibility) VALUES ('after-backup', 1, '{AFTER}', "
                    "'PRIVATE')", self.app.db)
        with open(os.path.join(self.app.data, "assets", "after.png"), "wb") as f:
            f.write(helpers.png(99))
        os.makedirs(os.path.join(self.app.data, ".thumbnail_cache"))
        with open(os.path.join(self.app.data, ".thumbnail_cache", "small.png"), "wb") as f:
            f.write(b"thumbnail")
        self.databases = self.names()
        self.addCleanup(self.drop_new_databases)

    # Looking at the world
    def names(self):
        return set(helpers.sql("SELECT datname FROM pg_database").split())

    def drop_new_databases(self):
        for name in self.names() - self.databases:
            helpers.sql(f"ALTER DATABASE \"{name}\" WITH ALLOW_CONNECTIONS true; DROP DATABASE \"{name}\" WITH (FORCE)")

    def refusing(self):
        """Databases that refuse connections: a swap left half done."""
        return helpers.sql("SELECT datname FROM pg_database WHERE NOT datallowconn AND datname <> 'template0'").split()

    def assets(self):
        folder = os.path.join(self.app.data, "assets")
        return sorted(os.listdir(folder)) if os.path.isdir(folder) else None

    def assert_old_side(self):
        """The live app as it was before the restore: the later note and photo are there, and it answers."""
        self.assertEqual(self.refusing(), [])
        self.assertEqual(helpers.sql(f"SELECT count(*) FROM memo WHERE content = '{AFTER}'", self.app.db).strip(), "1")
        self.assertIn("after.png", self.assets())
        self.assertTrue(self.app.answering())

    def assert_untouched(self):
        self.assert_old_side()
        self.assertEqual(self.names(), self.databases)              # the copies are removed
        self.assertTrue(os.path.isdir(os.path.join(self.app.data, ".thumbnail_cache")))
        self.assertFalse(os.path.exists(os.path.join(self.app.data, ".restore")))
        self.assertNotIn(("stop", "http"), self.app.asked)

    def assert_new_side(self):
        """The live app is the proven backup: the later note and photo are gone."""
        self.assertEqual(self.refusing(), [])
        self.assertEqual(helpers.sql(f"SELECT count(*) FROM memo WHERE content = '{AFTER}'", self.app.db).strip(), "0")
        self.assertEqual(int(helpers.sql("SELECT count(*) FROM memo", self.app.db)), self.manifest["tables"]["memo"]["rows"])
        self.assertEqual(self.assets(), self.backup_photos)
        self.assertFalse(os.path.exists(os.path.join(self.app.data, ".thumbnail_cache")))
        self.assertFalse(os.path.exists(os.path.join(self.app.data, ".restore")))
        self.assertTrue(self.app.answering())

    # Asking for it
    def ask(self, **change):
        return {"backup_id": self.manifest["backup_id"], "dump_sha256": self.manifest["dump"]["sha256"],
                "files_sha256": self.manifest["files"]["sha256"], "recipe": helpers.DEFAULT_RECIPE,
                "expected": {"tables": self.manifest["tables"]}, "job_id": secrets.token_hex(8), **change}

    def service(self):
        if not hasattr(self, "url"):
            self.url = f"http://127.0.0.1:{helpers.serve(self, restore_service.Handler).server_port}"
        return self.url

    def post(self, body, headers=None):
        status, answer = helpers.request("POST", self.service() + "/restore", {"Content-Type": "application/json",
                                                                               **(headers or {})},
                                         data=body if isinstance(body, bytes) else json.dumps(body).encode())
        return status, (json.loads(answer) if status == 202 else answer)

    def wait(self, job_id, limit=90):
        deadline = time.monotonic() + limit
        while time.monotonic() < deadline:
            status, body = helpers.get(f"{self.service()}/restore/{job_id}")
            self.assertEqual(status, 200)
            answer = json.loads(body)
            self.assertEqual(set(answer), {"state", "step", "steps", "error", "live_untouched"})
            if answer["state"] != "running":
                return answer
            time.sleep(0.05)
        self.fail("the restore did not finish")

    def restore(self, **change):
        status, answer = self.post(self.ask(**change))
        self.assertEqual(status, 202, answer)
        return self.wait(answer["job_id"])

    def assert_stopped_before_the_swap(self, answer):
        self.assertEqual((answer["state"], answer["live_untouched"]), ("error", True), answer)
        self.assertIn(answer["error"], restore_service.ERRORS.values())
        self.assert_untouched()

    def box_file(self, name):
        parent = self.box.folder_named("restore-drill", "backups", self.manifest["backup_id"])
        [found] = [f for f in self.box.files.values() if f["parent"] == parent and f["name"] == name]
        return found

    def replace_in_box(self, name, data):
        """As if Box held other bytes under this name (and the record had proven them)."""
        self.box_file(name).update(data=data, sha1=hashlib.sha1(data).hexdigest())
        return hashlib.sha256(data).hexdigest()

    def half_done(self, step):
        """A swap killed in place of STEP, its record left as a crash would leave it. Gives the record."""
        job = restore_service.Job(self.ask())
        restore_service.prepare(job)
        with mock.patch.object(restore_service, "SWAP_STEPS", SwapSteps.failing(None, step, Killed())), \
                self.assertRaises(Killed):
            restore_service.swap(job)
        return job.record

    def then(self, step, do):
        """The swap's steps, with DO() run right after STEP."""
        return [(name, (lambda f: lambda job: (f(job), do())[0])(f)) if name == step else (name, f)
                for name, f in restore_service.SWAP_STEPS]

    def manifests(self):
        return [f for f in self.box.files.values() if f["name"] == "manifest.json"]


class Prepare(Live):
    def test_beside_the_live_app(self):
        answers, done = [], threading.Event()

        def watch():
            while not done.is_set():
                answers.append(self.app.answering())
                time.sleep(0.05)
        watcher = threading.Thread(target=watch)
        watcher.start()
        job = restore_service.Job(self.ask())
        try:
            restore_service.prepare(job)
        finally:
            done.set()
            watcher.join()
        self.assertTrue(answers and all(answers), answers)          # the live app answered all the time
        self.assert_old_side()
        [new] = self.names() - self.databases
        self.assertEqual(int(helpers.sql("SELECT count(*) FROM memo", new)), self.manifest["tables"]["memo"]["rows"])
        self.assertEqual(sorted(os.listdir(os.path.join(self.app.data, ".restore", "assets"))), self.backup_photos)
        self.assertNotIn(("stop", "http"), self.app.asked)

    def test_the_recipe_is_the_one_shared_with_the_bench(self):
        from common import recipe
        with mock.patch.object(recipe, "run", wraps=recipe.run) as ran:
            restore_service.prepare(restore_service.Job(self.ask()))
        self.assertEqual(ran.call_count, 1)
        self.assertTrue(ran.call_args.args[4].startswith(os.path.join(self.app.data, ".restore")))


class StoppedBeforeTheSwap(Live):
    def test_a_wrong_hash(self):
        for change in ({"dump_sha256": "0" * 64}, {"files_sha256": "0" * 64}):
            with self.subTest(change):
                self.assert_stopped_before_the_swap(self.restore(**change))

    def test_a_broken_dump(self):
        with open(os.path.join(self.work, "memos.dump"), "rb") as f:
            data = f.read()
        sha = self.replace_in_box("memos.dump", data[:len(data) // 2])
        self.assert_stopped_before_the_swap(self.restore(dump_sha256=sha))

    def test_a_photo_missing_from_the_archive(self):
        folder = os.path.join(helpers.workdir(self), "assets")
        os.makedirs(folder)
        for name in self.backup_photos[1:]:
            shutil.copy(os.path.join(self.app.data, "assets", name), folder)
        path = os.path.join(helpers.workdir(self), "files.tar.gz")
        with tarfile.open(path, "w:gz") as tar:
            tar.add(folder, arcname="assets")
        with open(path, "rb") as f:
            sha = self.replace_in_box("files.tar.gz", f.read())
        self.assert_stopped_before_the_swap(self.restore(files_sha256=sha))

    def test_counts_that_differ(self):
        tables = {**self.manifest["tables"], "memo": {**self.manifest["tables"]["memo"],
                                                      "rows": self.manifest["tables"]["memo"]["rows"] + 1}}
        self.assert_stopped_before_the_swap(self.restore(expected={"tables": tables}))

    def test_box_down(self):
        self.box.outage = lambda: 500
        self.assert_stopped_before_the_swap(self.restore())

    def test_a_backup_that_is_not_in_box(self):
        self.assert_stopped_before_the_swap(self.restore(backup_id="2020-01-01T020003Z"))

    def test_a_full_disk(self):
        with mock.patch.object(tarfile.TarFile, "extractall", side_effect=OSError(28, "No space left on device")):
            self.assert_stopped_before_the_swap(self.restore())

    def test_the_errors_are_fixed_words(self):
        said = {self.restore(dump_sha256="0" * 64)["error"]}
        self.box.outage = lambda: 500
        said.add(self.restore()["error"])
        self.assertEqual(len(said), 2, said)                         # each says what went wrong
        for words in restore_service.ERRORS.values():
            self.assertNotIn("/", words)

    def test_odd_requests(self):
        for body in (b"", b"not json", b"[]", {**self.ask(), "dump_sha256": "x"}, {**self.ask(), "backup_id": "../x"},
                     {k: v for k, v in self.ask().items() if k != "files_sha256"}, {**self.ask(), "expected": None},
                     {**self.ask(), "recipe": {**helpers.DEFAULT_RECIPE, "steps": [{"type": "shell"}]}},
                     {**self.ask(), "recipe": {**helpers.DEFAULT_RECIPE, "steps": list(reversed(
                         helpers.DEFAULT_RECIPE["steps"]))}},
                     {k: v for k, v in self.ask().items() if k != "job_id"}, {**self.ask(), "job_id": "../x"},
                     {**self.ask(), "job_id": 5}):
            with self.subTest(body):
                self.assertEqual(self.post(body)[0], 400)
        self.assert_untouched()

    def test_unknown_job(self):
        self.assertEqual(helpers.get(self.service() + "/restore/nothing")[0], 404)


class OneAtATime(Live):
    def blocked(self):
        """Holds every Box download until the returned event is set."""
        release, real = threading.Event(), box.download

        def download(*args, **kwargs):
            release.wait(30)
            return real(*args, **kwargs)
        patcher = mock.patch.object(box, "download", download)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(release.set)
        return release

    def test_one_restore_at_a_time(self):
        release = self.blocked()
        status, first = self.post(self.ask())
        self.assertEqual(status, 202)
        self.assertEqual(self.post(self.ask())[0], 409)
        release.set()
        self.assertEqual(self.wait(first["job_id"])["state"], "done")
        status, again = self.post(self.ask())                       # and again once it is done
        self.assertEqual(status, 202)
        self.wait(again["job_id"])

    def lock(self):
        f = open(settings.APP_LOCK, "a")
        self.addCleanup(f.close)
        return f

    def test_not_while_a_backup_runs(self):
        held = self.lock()
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)             # as the 02:00 backup holds it
        self.assertEqual(self.post(self.ask())[0], 409)
        self.assert_untouched()

    def test_a_restore_holds_the_lock(self):
        release = self.blocked()
        status, job = self.post(self.ask())
        self.assertEqual(status, 202)
        with self.assertRaises(BlockingIOError):
            fcntl.flock(self.lock(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        release.set()
        self.wait(job["job_id"])
        fcntl.flock(self.lock(), fcntl.LOCK_EX | fcntl.LOCK_NB)      # let go once it is done

    def test_cut_off_is_a_backup_too(self):
        held = self.lock()
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        made, real = [], backup.make
        thread = threading.Thread(target=demo.cut_off)
        with redirect_stdout(io.StringIO()), mock.patch.object(backup, "make",
                                                               lambda *a, **k: (made.append(time.monotonic()),
                                                                                real(*a, **k))[1]):
            thread.start()
            time.sleep(1)
            released = time.monotonic()
            fcntl.flock(held, fcntl.LOCK_UN)
            thread.join(60)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(made), 1)
        self.assertGreater(made[0], released)                        # the dump waited for the lock

    def test_a_backup_waits_for_a_restore(self):
        held = self.lock()
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        manifests = lambda: [f for f in self.box.files.values() if f["name"] == "manifest.json"]
        codes = []
        thread = threading.Thread(target=lambda: codes.append(backup.main([])))
        with redirect_stdout(io.StringIO()):
            thread.start()
            time.sleep(1.2)                                          # also a new second, so a new backup ID
            self.assertEqual(len(manifests()), 1)                    # it waits
            fcntl.flock(held, fcntl.LOCK_UN)
            thread.join(60)
        self.assertEqual((codes, len(manifests())), ([0], 2))

    def test_the_same_job_again(self):
        # the agent sends its own job ID, and sends it again if the first answer got lost: one restore only
        release = self.blocked()
        body = self.ask()
        status, first = self.post(body)
        self.assertEqual((status, first), (202, {"job_id": body["job_id"]}))
        self.assertEqual(self.post(body), (202, first))
        release.set()
        self.assertEqual(self.wait(body["job_id"])["state"], "done")
        self.assertEqual(self.post(body), (202, first))               # also once it is done
        self.assertEqual(self.app.asked.count(("stop", "http")), 1)

    def test_no_backup_of_a_half_swapped_app(self):
        self.half_done("assets_in")
        before = len(self.manifests())
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(backup.main([]), 1)
            self.assertEqual(demo.cut_off(), 1)
        self.assertEqual(len(self.manifests()), before)              # nothing uploaded
        self.assertIn("swap", out.getvalue())


class Swap(Live):
    def test_normal(self):
        answer = self.restore()
        self.assertEqual((answer["state"], answer["error"], answer["live_untouched"]), ("done", None, False), answer)
        names = [s["name"] for s in answer["steps"]]
        self.assertEqual(names[0], "download")
        self.assertIn("swap", names)
        for s in answer["steps"]:
            self.assertTrue(type(s["seconds"]) in (int, float) and s["seconds"] >= 0, s)
        self.assert_new_side()
        [before] = self.names() - self.databases                    # what was replaced is kept
        self.assertEqual(helpers.sql(f"SELECT count(*) FROM memo WHERE content = '{AFTER}'", before).strip(), "1")
        [aside] = [n for n in os.listdir(self.app.data) if n.startswith(".assets-before-")]
        self.assertIn("after.png", os.listdir(os.path.join(self.app.data, aside)))
        services = [c for c in self.app.calls() if c[:1] == ["services"]]
        self.assertEqual(services, [["services", "stop", "http"], ["services", "start", "http"]])

    def test_the_next_restore_removes_the_last_ones_copies(self):
        self.assertEqual(self.restore()["state"], "done")
        self.assertEqual(self.restore()["state"], "done")
        self.assertEqual(len(self.names() - self.databases), 1)
        self.assertEqual(len([n for n in os.listdir(self.app.data) if n.startswith(".assets-before-")]), 1)

    def test_the_live_database_is_missing(self):
        helpers.sql(f"DROP DATABASE {self.app.db} WITH (FORCE)")
        self.databases = self.names()
        self.assertEqual(self.restore()["state"], "done")
        self.assert_new_side()
        self.assertEqual(self.names() - self.databases, {self.app.db})     # nothing else: there was nothing to keep

    def test_the_live_photo_folder_is_missing(self):
        shutil.rmtree(os.path.join(self.app.data, "assets"))
        self.assertEqual(self.restore()["state"], "done")
        self.assert_new_side()

    def test_it_waits_until_memos_is_gone(self):
        # Live, "services stop http" returns while Memos still answers. Nothing may be touched before it is gone.
        self.app.stop_delay = 0.7
        seen = []
        steps = [(name, (lambda f: lambda job: (seen.append(self.app.answering()), f(job))[1])(f))
                 if name == "close_db" else (name, f) for name, f in restore_service.SWAP_STEPS]
        with mock.patch.object(restore_service, "SWAP_STEPS", steps):
            self.assertEqual(self.restore()["state"], "done")
        self.assertEqual(seen, [False])
        self.assert_new_side()


class SwapSteps(Live):
    def test_the_steps(self):
        self.assertEqual([name for name, _ in restore_service.SWAP_STEPS], SWAP_STEPS)

    def failing(self, step, error):
        def boom(job):
            raise error
        return [(name, boom if name == step else f) for name, f in restore_service.SWAP_STEPS]

    def test_a_failure_at_each_step_is_undone(self):
        for step in SWAP_STEPS:
            with self.subTest(step):
                job = restore_service.Job(self.ask())
                restore_service.prepare(job)
                with mock.patch.object(restore_service, "SWAP_STEPS", self.failing(step, RuntimeError("boom"))), \
                        self.assertRaises(Exception):
                    restore_service.swap(job)
                self.assert_old_side()
                self.assertTrue(os.path.isdir(os.path.join(self.app.data, "assets")))
                self.assertEqual(self.names(), self.databases)      # the new copy is gone too

    def test_killed_at_each_step_the_next_start_repairs_it(self):
        for step in SWAP_STEPS:
            with self.subTest(step):
                job = restore_service.Job(self.ask())
                restore_service.prepare(job)
                with mock.patch.object(restore_service, "SWAP_STEPS", self.failing(step, Killed())), \
                        self.assertRaises(Killed):
                    restore_service.swap(job)
                restore_service.repair()                            # what the next start does first
                self.assert_old_side()
                restore_service.repair()                            # and again: nothing more to do
                self.assert_old_side()
                self.assertEqual(self.names(), self.databases)
                self.assertFalse(os.path.exists(os.path.join(self.app.data, ".restore")))

    def test_a_failure_during_undo_is_repaired_at_the_next_start(self):
        job = restore_service.Job(self.ask())
        restore_service.prepare(job)
        with mock.patch.object(restore_service, "SWAP_STEPS", self.failing("assets_in", Killed())), \
                mock.patch.object(restore_service, "undo", side_effect=Killed()), self.assertRaises(Killed):
            restore_service.swap(job)
        restore_service.repair()
        self.assert_old_side()

    def test_the_service_repairs_when_it_starts(self):
        job = restore_service.Job(self.ask())
        restore_service.prepare(job)
        with mock.patch.object(restore_service, "SWAP_STEPS", self.failing("assets_aside", Killed())), \
                self.assertRaises(Killed):
            restore_service.swap(job)
        self.assertFalse(self.app.answering())                       # half done right now: Memos is stopped
        port = helpers.free_port()
        env = {k: v for k, v in os.environ.items() if not k.startswith("RD_")}
        env |= {"RD_PG_BIN": settings.PG_BIN, "RD_MEMOS_DB": settings.MEMOS_DB, "RD_MEMOS_DATA": settings.MEMOS_DATA,
                "RD_MEMOS_URL": settings.MEMOS_URL, "RD_MEMOS": settings.MEMOS, "RD_SPRITE_ENV": shlex.join(settings.SPRITE_ENV),
                "RD_RESTORE_PORT": str(port), "RD_LISTEN_HOST": "127.0.0.1", "RD_APP_LOCK": settings.APP_LOCK,
                "RD_MEMOS_STOP_S": "3", "RD_MEMOS_START_S": "5", "RD_GATEWAY_URL": settings.GATEWAY_URL}
        proc = subprocess.Popen([sys.executable, "-m", "app.restore_service"], cwd=helpers.ROOT, env=env,
                                stderr=subprocess.DEVNULL)
        self.addCleanup(proc.wait)
        self.addCleanup(proc.terminate)
        for _ in range(300):
            try:
                if helpers.get(f"http://127.0.0.1:{port}/health")[0] == 200:
                    break
            except OSError:
                time.sleep(0.05)
        else:
            self.fail("the restore service did not start")
        self.assert_old_side()


class Repair(Live):
    """Every deploy restarts the restore service, so repair() often runs next to leftovers that are no half-done swap.
    It acts only on a swap that was recorded as started, never on a guess from what exists."""

    def before_copies(self):
        return (sorted(self.names() - self.databases),
                sorted(n for n in os.listdir(self.app.data) if n.startswith(".assets-before-")))

    def test_after_a_successful_restore_it_changes_nothing(self):
        self.assertEqual(self.restore()["state"], "done")
        helpers.sql("INSERT INTO memo (uid, creator_id, content, visibility) VALUES ('later', 1, 'after the restore', "
                    "'PRIVATE')", self.app.db)
        copies, asked = self.before_copies(), len(self.app.asked)
        restore_service.repair()
        self.assertEqual(self.before_copies(), copies)
        self.assertEqual(len(copies[0]), 1)
        self.assertEqual(self.app.asked[asked:], [])                # Memos is not stopped
        self.assertEqual(helpers.sql("SELECT count(*) FROM memo WHERE uid = 'later'", self.app.db).strip(), "1")
        self.assertTrue(self.app.answering())

    def test_a_missing_live_database_is_no_half_done_swap(self):
        self.assertEqual(self.restore()["state"], "done")
        copies = self.before_copies()
        helpers.sql(f"DROP DATABASE {self.app.db} WITH (FORCE)")   # destroy database, later
        shutil.rmtree(os.path.join(self.app.data, "assets"))
        restore_service.repair()
        self.assertNotIn(self.app.db, self.names())                 # the old one is not brought back
        self.assertEqual(self.before_copies()[1], copies[1])
        self.assertEqual(sorted(self.names() - self.databases), copies[0])
        self.assertFalse(os.path.exists(os.path.join(self.app.data, "assets")))

    def killed_in_prepare(self, where, name):
        with mock.patch.object(where, name, side_effect=Killed()), self.assertRaises(Killed):
            restore_service.prepare(restore_service.Job(self.ask()))
        restore_service.repair()
        self.assert_untouched()

    def test_killed_after_the_new_database_exists(self):
        from common import pg
        self.killed_in_prepare(pg, "restore")

    def test_killed_while_unpacking(self):
        self.killed_in_prepare(tarfile.TarFile, "extractall")


class KilledInsideAStep(Live):
    """Killed after part of a step did its work: undo decides from what is really there, and is safe twice."""

    def kill(self, where, name, when):
        """Runs the real WHERE.NAME, and stands in for a kill once WHEN(args) says so: before it if WHEN gives
        "before", after it if "after"."""
        real = getattr(where, name)

        def wrapper(*args, **kwargs):
            moment = when(*args)
            if moment == "before":
                raise Killed()
            done = real(*args, **kwargs)
            if moment == "after":
                raise Killed()
            return done
        job = restore_service.Job(self.ask())
        restore_service.prepare(job)
        with mock.patch.object(where, name, wrapper), self.assertRaises(Killed):
            restore_service.swap(job)
        restore_service.repair()
        self.assert_old_side()
        self.assertEqual(self.names(), self.databases)
        restore_service.repair()
        self.assert_old_side()

    def test_after_connections_are_refused_before_sessions_end(self):
        from common import pg
        self.kill(pg, "psql", lambda env, sql, **v: "before" if "pg_terminate_backend" in sql else None)

    def test_after_the_databases_are_renamed(self):
        from common import pg
        self.kill(pg, "psql", lambda env, sql, **v: "after" if "RENAME" in sql.upper() else None)

    def test_after_the_photos_are_moved_aside(self):
        self.kill(os, "rename", lambda src, dst: "after" if ".assets-before-" in str(dst) else None)

    def test_after_the_new_photos_are_moved_in(self):
        self.kill(os, "rename", lambda src, dst: "after" if str(src).endswith(os.path.join(".restore", "assets"))
                  else None)


class Undo(Live):
    """undo() decides from what is really there. It stops Memos before it touches anything, never skips the
    photos, and forgets the swap only once Memos runs on the old data again."""

    def test_a_photo_folder_made_in_between(self):
        self.half_done("assets_in")                                 # the live photos are aside, none moved in
        os.makedirs(os.path.join(self.app.data, "assets"))          # a Memos started in between made a new one
        with open(os.path.join(self.app.data, "assets", "new.png"), "wb") as f:
            f.write(b"new")
        restore_service.repair()
        self.assert_old_side()
        self.assertNotIn("new.png", self.assets())
        self.assertEqual([n for n in os.listdir(self.app.data) if n.startswith(".assets-before-")], [])
        self.assertEqual(self.names(), self.databases)

    def test_memos_is_stopped_before_anything_is_touched(self):
        self.half_done("close_db")                                  # Memos stopped, nothing renamed yet
        self.app.start_now()                                        # and someone started it again
        seen, psql, rename = [], pg.psql, os.rename

        def watched(real, touches):
            def wrapper(*args, **kwargs):
                if touches(*args):
                    seen.append(self.app.answering())
                return real(*args, **kwargs)
            return wrapper
        with mock.patch.object(pg, "psql", watched(psql, lambda env, sql, **v: "ALTER" in sql)), \
                mock.patch.object(os, "rename", watched(rename, lambda src, dst: True)):
            restore_service.repair()
        self.assertTrue(seen)
        self.assertEqual(set(seen), {False})
        self.assert_old_side()

    def test_a_short_postgres_outage(self):
        # the step fails and Postgres is away for a moment: the undo tries again, for a limited time
        down, psql = [0], pg.psql

        def flaky(env, sql, **variables):
            if down[0]:
                down[0] -= 1
                raise pg.PgError("the database system is starting up")
            return psql(env, sql, **variables)

        def boom(job):
            down[0] = 3
            raise RuntimeError("boom")
        steps = [(name, boom if name == "assets_in" else f) for name, f in restore_service.SWAP_STEPS]
        with mock.patch.object(pg, "psql", flaky), mock.patch.object(restore_service, "SWAP_STEPS", steps):
            answer = self.restore()
        self.assertEqual((answer["state"], answer["error"], answer["live_untouched"]),
                         ("error", restore_service.ERRORS["swap"], False), answer)
        self.assert_old_side()
        self.assertEqual(self.names(), self.databases)

    def test_a_new_restore_repairs_a_swap_left_half_done(self):
        self.half_done("assets_in")
        answer = self.restore(dump_sha256="0" * 64)                 # it stops before its own swap
        self.assertEqual((answer["state"], answer["live_untouched"]), ("error", False), answer)   # but it touched
        self.assert_old_side()
        self.assertEqual(self.names(), self.databases)
        self.assertEqual(self.restore()["state"], "done")
        self.assert_new_side()


class KilledInsideUndo(Live):
    """undo() itself killed at every point, then the next start's repair, twice. "memos_restore_X is gone" means
    "the rename happened", so the new database may only go once the record is gone."""

    WATCHED = ((pg, "psql"), (os, "rename"), (shutil, "rmtree"), (restore_service, "_service"),
               (restore_service, "_forget"), (restore_service, "_drop"))

    def test_killed_at_every_point(self):
        point = 0
        while True:
            with self.subTest(point=point):
                record, calls = self.half_done("app_opens"), [0]        # all swapped, Memos on the new data

                def watched(real):
                    def wrapper(*args, **kwargs):
                        calls[0] += 1
                        if calls[0] == point + 1:
                            raise Killed()
                        return real(*args, **kwargs)
                    return wrapper
                with contextlib.ExitStack() as patches:
                    for where, name in self.WATCHED:
                        patches.enter_context(mock.patch.object(where, name, watched(getattr(where, name))))
                    try:
                        restore_service.undo(record)
                        finished = True
                    except Killed:
                        finished = False
                restore_service.repair()
                self.assert_old_side()
                restore_service.repair()
                self.assert_old_side()
                self.assertEqual(self.names(), self.databases)
                self.assertFalse(os.path.exists(os.path.join(self.app.data, ".restore")))
            if finished:
                break
            point += 1
        self.assertGreater(point, 10)


class Commit(Live):
    """The commit point and what is said about the live app."""

    def test_a_failed_commit_is_undone_at_once(self):
        real, calls = restore_service._forget, []

        def forget():
            calls.append(1)
            if len(calls) == 1:
                raise OSError(5, "Input/output error")
            return real()
        with mock.patch.object(restore_service, "_forget", forget):
            answer = self.restore()
        self.assertEqual((answer["state"], answer["live_untouched"]), ("error", False), answer)
        self.assertNotIn("Nothing was changed", answer["error"])
        self.assert_old_side()
        self.assertEqual(self.names(), self.databases)
        self.assertFalse(os.path.exists(os.path.join(self.app.data, ".restore")))

    def test_the_photos_are_on_disk_before_the_commit_point(self):
        order, real = [], restore_service._forget
        with mock.patch.object(os, "sync", lambda: order.append("sync")), \
                mock.patch.object(restore_service, "_forget", lambda: (order.append("forget"), real())[1]):
            self.assertEqual(self.restore()["state"], "done")
        self.assertEqual(order[:2], ["sync", "forget"])

    def test_a_note_written_at_once_after_the_start(self):
        note = lambda: helpers.sql("INSERT INTO memo (uid, creator_id, content, visibility) VALUES ('at-once', 1, "
                                   "'written at once', 'PRIVATE')", self.app.db)
        with mock.patch.object(restore_service, "SWAP_STEPS", self.then("start_app", note)):
            answer = self.restore()
        self.assertEqual(answer["state"], "done", answer)
        self.assertEqual(helpers.sql("SELECT count(*) FROM memo WHERE uid = 'at-once'", self.app.db).strip(), "1")

    def test_a_memos_that_asks_to_be_set_up_is_undone(self):
        empty = lambda: helpers.sql('DELETE FROM "user"', self.app.db)
        with mock.patch.object(restore_service, "SWAP_STEPS", self.then("start_app", empty)):
            answer = self.restore()
        self.assertEqual((answer["state"], answer["error"]), ("error", restore_service.ERRORS["opens"]), answer)
        self.assert_old_side()

    def test_one_failed_health_answer_is_no_proof_that_memos_is_gone(self):
        self.app.stop_delay = 0.7
        real, asked, seen = restore_service._answering, [], []

        def answering():
            asked.append(1)
            return False if len(asked) == 1 else real()             # a timeout, or a 503, once
        look = lambda: seen.append(self.app.answering())
        steps = [(name, (lambda f: lambda job: (look(), f(job))[1])(f)) if name == "close_db" else (name, f)
                 for name, f in restore_service.SWAP_STEPS]
        with mock.patch.object(restore_service, "_answering", answering), \
                mock.patch.object(restore_service, "SWAP_STEPS", steps):
            self.assertEqual(self.restore()["state"], "done")
        self.assertEqual(seen, [False])


class Untouched(Live):
    """live_untouched is true only if the live app really was not touched, and answers."""

    def test_the_stop_fails_and_so_does_the_clean_up(self):
        self.app.stop_fails = True
        with mock.patch.object(restore_service, "_drop", side_effect=pg.PgError("gone")):
            answer = self.restore()
        self.assertEqual((answer["state"], answer["error"], answer["live_untouched"]),
                         ("error", restore_service.ERRORS["stop"], True), answer)
        self.assert_old_side()

    def test_memos_goes_late(self):
        self.app.stop_delay = 4                                      # gone after MEMOS_STOP_S
        answer = self.restore()
        self.assertEqual((answer["state"], answer["live_untouched"]), ("error", False), answer)
        self.assertEqual(self.names(), self.databases)


class AfterEarlierRestores(Live):
    def test_a_failed_swap_without_a_live_database(self):
        helpers.sql(f"DROP DATABASE {self.app.db} WITH (FORCE)")
        self.databases = self.names()
        with mock.patch.object(restore_service, "SWAP_STEPS", SwapSteps.failing(None, "assets_in", RuntimeError("x"))):
            answer = self.restore()
        self.assertEqual((answer["state"], answer["live_untouched"]), ("error", False), answer)
        self.assertEqual(self.names(), self.databases)              # no copies, and no live one made up
        self.assertEqual(self.restore()["state"], "done")           # a second Restore then works
        self.assert_new_side()

    def test_a_failed_restore_keeps_the_earlier_copies(self):
        self.assertEqual(self.restore()["state"], "done")
        kept = (self.names(), sorted(n for n in os.listdir(self.app.data) if n.startswith(".assets-before-")))
        self.assertEqual(self.restore(dump_sha256="0" * 64)["state"], "error")      # before the swap
        with mock.patch.object(restore_service, "SWAP_STEPS", SwapSteps.failing(None, "clear_thumbnails",
                                                                                RuntimeError("x"))):
            self.assertEqual(self.restore()["state"], "error")       # during the swap
        self.assertEqual((self.names(), sorted(n for n in os.listdir(self.app.data) if n.startswith(".assets-before-"))),
                         kept)

    def test_two_restores_in_one_second(self):
        at = settings.now()
        with mock.patch.object(settings, "now", return_value=at):
            first, second = restore_service.Job(self.ask()), restore_service.Job(self.ask())
            restore_service.prepare(first)
            restore_service.prepare(second)                         # no clash over the work names
            self.assertEqual(len(self.names() - self.databases), 2)

    def test_held_awake(self):
        self.restore()
        awake = [c for c in self.app.calls() if c[:1] == ["keep-awake"]]
        self.assertEqual((awake[0], awake[-1]), (["keep-awake", "--for", "15m"], ["keep-awake", "--release"]))


class TheApp(Live):
    """Starting and stopping Memos from inside, as measured live: the stop goes on after the command returns."""

    def test_stop_never_takes_effect(self):
        self.app.stop_delay = None
        began = time.monotonic()
        answer = self.restore()
        self.assertLess(time.monotonic() - began, 3 + 20)           # it gives up after MEMOS_STOP_S
        self.assertEqual((answer["state"], answer["live_untouched"]), ("error", False), answer)   # it may still go
        self.assertIn(answer["error"], restore_service.ERRORS.values())
        self.assert_old_side()
        self.assertEqual(self.names(), self.databases)

    def test_stop_exits_non_zero(self):
        self.app.stop_fails = True
        answer = self.restore()
        self.assertEqual((answer["state"], answer["live_untouched"]), ("error", True), answer)
        self.assert_old_side()
        self.assertEqual(self.app.asked[-1], ("start", "http"))    # the TERM may land later: nobody else would start it

    def test_memos_already_stopped(self):
        # measured live: the exit code of sprite-env services says nothing. Only the Memos process counts.
        self.app.stop_now()
        self.app.stop_fails = True
        self.assertEqual(self.restore()["state"], "done")
        self.assert_new_side()

    def test_a_stop_that_exits_non_zero_but_lands_later(self):
        real = self.app.service

        def service(what):
            if what != "stop":
                return real(what)
            timer = threading.Timer(0.5, self.app.stop_now)          # the TERM lands after the command returned 1
            timer.daemon = True
            timer.start()
            return False
        self.app.service = service
        self.restore()
        time.sleep(1)
        self.assertTrue(self.app.answering())                        # Memos is not left stopped

    def test_started_again_when_the_stop_never_takes_effect(self):
        self.app.stop_delay = None
        self.restore()
        self.assertEqual(self.app.asked[-1], ("start", "http"))

    def test_start_fails_once(self):
        self.app.start_mode = "fail once"
        answer = self.restore()
        self.assertEqual((answer["state"], answer["live_untouched"]), ("error", False), answer)    # touched, and undone
        self.assert_old_side()

    def test_memos_does_not_answer_after_the_start_once(self):
        self.app.start_mode = "dead once"
        answer = self.restore()
        self.assertEqual((answer["state"], answer["live_untouched"]), ("error", False), answer)
        self.assert_old_side()

    def test_memos_never_answers_again(self):
        self.app.start_mode = "dead"
        answer = self.restore()
        self.assertEqual((answer["state"], answer["live_untouched"]), ("error", False), answer)   # never "untouched"
        self.assertIn(answer["error"], restore_service.ERRORS.values())
        self.assertFalse(self.app.answering())
        self.assertEqual(self.refusing(), [])                       # the data is the old one again
        self.assertEqual(helpers.sql(f"SELECT count(*) FROM memo WHERE content = '{AFTER}'", self.app.db).strip(), "1")


class Opens(Live):
    def test_the_notes_the_photos_and_the_password(self):
        self.assertEqual(self.restore()["state"], "done")
        headers = {"Authorization": "Bearer " + helpers.TOKEN}       # the seed's own token is in the backup
        status, body = helpers.request("GET", self.app.url + "/api/memos?pageSize=1000", headers)
        self.assertEqual(status, 200)
        text = body.decode()
        self.assertIn("note 3", text)
        self.assertNotIn(AFTER, text)                                # the loss the page predicted
        self.assertEqual(self.app.sign_in(), 200)                    # the password still works
        self.assertEqual(self.app.sign_in("wrong"), 400)
        uid, name = helpers.sql("SELECT uid, filename FROM attachment ORDER BY id LIMIT 1", self.app.db).strip().split("|")
        status, data = helpers.request("GET", f"{self.app.url}/file/attachments/{uid}/{name}", headers)
        self.assertEqual(status, 200)
        [photo] = [p for p in self.manifest["photos"] if p["id"] == uid]
        self.assertEqual(hashlib.sha256(data).hexdigest(), photo["sha256"])

    def test_health(self):
        status, body = helpers.get(self.service() + "/health")
        self.assertEqual((status, json.loads(body)), (200, {"ok": True, "notes": 13}))


class FromTheInternet(Live):
    def test_refused(self):
        public = {"x-sprite-public-internet": "1"}
        self.assertEqual(self.post(self.ask(), public)[0], 403)
        for path in ("/health", "/restore/anything"):
            self.assertEqual(helpers.request("GET", self.service() + path, public)[0], 403, path)
        self.assert_untouched()


class Destroy(Live):
    """ops.demo destroy notes|database: the two disasters, on purpose, and only with a last good backup to go back to."""

    def prove(self, data=None, name="2027-01-01T050002Z.json", **change):
        root = self.box.folder_named("restore-drill")
        folder = self.box.folder_named("restore-drill", "last-good") or self.box.add_folder("last-good", root)
        record = {"format": 1, "backup_id": self.manifest["backup_id"], "taken_at": self.manifest["taken_at"],
                  "proven_at": self.manifest["taken_at"], "run_id": self.manifest["backup_id"],
                  "dump_sha256": self.manifest["dump"]["sha256"], "files_sha256": self.manifest["files"]["sha256"],
                  "recipe": helpers.DEFAULT_RECIPE, "tables": self.manifest["tables"], "facts": self.manifest["facts"],
                  "photos": "pass", **change}
        self.box.add_file(name, folder, data if data is not None else json.dumps(record).encode())

    def destroy(self, *args):
        with redirect_stdout(io.StringIO()) as out:
            try:
                code = demo.main(["destroy", *args])
            except SystemExit as e:
                code = e.code
        self.said = out.getvalue()
        self.assertNotIn(helpers.SECRET_WORD, self.said)
        return code

    def assert_nothing_destroyed(self):
        self.assertIn(self.app.db, self.names())
        self.assertEqual(helpers.sql(f"SELECT count(*) FROM memo WHERE content = '{AFTER}'", self.app.db).strip(), "1")
        self.assertIn("after.png", self.assets())

    def test_not_without_yes_really(self):
        self.prove()
        for what in ("notes", "database"):
            self.assertNotEqual(self.destroy(what), 0)
            self.assertNotEqual(self.destroy(what, "--yes"), 0)
        self.assert_nothing_destroyed()

    def test_not_without_a_last_good_record(self):
        for what in ("notes", "database"):
            self.assertNotEqual(self.destroy(what, "--yes-really"), 0)
        self.prove(b"{")                                            # unreadable is no better
        self.assertNotEqual(self.destroy("notes", "--yes-really"), 0)
        self.box.outage = lambda: 500
        self.assertNotEqual(self.destroy("database", "--yes-really"), 0)
        self.assert_nothing_destroyed()

    def test_not_with_a_record_restore_could_not_use(self):
        for n, change in enumerate(({"dump_sha256": "0" * 64}, {"files_sha256": "0" * 64}, {"tables": "x"},
                                    {"recipe": {**helpers.DEFAULT_RECIPE, "steps": [{"type": "shell"}]}},
                                    {"backup_id": "2020-01-01T020003Z"}, {"backup_id": "../x"})):
            with self.subTest(change):
                self.prove(name=f"2027-01-02T0500{n:02d}Z.json", **change)      # the newest one is the one used
                self.assertNotEqual(self.destroy("database", "--yes-really"), 0)
                self.assertIn("nothing was destroyed", self.said)
        self.assert_nothing_destroyed()

    def test_not_while_a_backup_or_a_restore_runs(self):
        self.prove()
        held = open(settings.APP_LOCK, "a")
        self.addCleanup(held.close)
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        began = time.monotonic()
        self.assertNotEqual(self.destroy("notes", "--yes-really"), 0)
        self.assertLess(time.monotonic() - began, 2)                 # it does not wait
        self.assertIn("running", self.said)
        self.assert_nothing_destroyed()

    def test_not_while_a_swap_is_half_done(self):
        self.prove()
        os.makedirs(os.path.join(self.app.data, ".restore"))
        with open(os.path.join(self.app.data, ".restore", "swap.json"), "w") as f:
            f.write("{}")
        self.assertNotEqual(self.destroy("notes", "--yes-really"), 0)
        self.assertIn("swap", self.said)
        self.assert_nothing_destroyed()

    def test_notes(self):
        self.prove()
        self.assertEqual(self.destroy("notes", "--yes-really"), 0, self.said)
        for table in ("memo", "attachment", "memo_relation", "memo_share", "reaction"):
            self.assertEqual(helpers.sql(f"SELECT count(*) FROM {table}", self.app.db).strip(), "0", table)
        self.assertEqual(helpers.sql('SELECT count(*) FROM "user"', self.app.db).strip(), "1")     # the account stays
        for folder in ("assets", ".thumbnail_cache"):
            self.assertFalse(os.path.exists(os.path.join(self.app.data, folder)), folder)

    def test_database(self):
        self.prove()
        self.assertEqual(self.destroy("database", "--yes-really"), 0, self.said)
        self.assertNotIn(self.app.db, self.names())

    def test_and_restore_brings_it_back(self):
        self.prove()
        self.assertEqual(self.destroy("database", "--yes-really"), 0, self.said)
        self.databases = self.names()
        self.assertEqual(self.restore()["state"], "done")
        self.assert_new_side()

    def test_memos_gone_after_the_database(self):
        self.prove()
        self.assertEqual(self.destroy("database", "--yes-really"), 0, self.said)
        self.databases = self.names()
        self.app.stop_now()                                          # without its database Memos exits
        self.app.stop_fails = True
        self.assertEqual(self.restore()["state"], "done")
        self.assert_new_side()


if __name__ == "__main__":
    unittest.main()
