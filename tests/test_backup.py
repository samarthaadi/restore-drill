import hashlib
import io
import json
import gc
import os
import shutil
import subprocess
import tarfile
import time
import unittest
import warnings
from contextlib import redirect_stdout
from unittest import mock

from app import backup
from common import pg, settings
from tests import helpers

AT = "2027-01-01T00:00:00Z"      # after every seeded note


class Psql(unittest.TestCase):
    def setUp(self):
        self.db = helpers.fresh_db(self)
        self.env = pg.env(self.db, "memos")

    def test_values_come_back_unchanged(self):
        for value in ("it's", 'say "hi"', "back\\slash", "'; DROP TABLE x; --", ":'v' :\"v\"", "ünï ✓", "", "  "):
            self.assertEqual(pg.psql(self.env, "SELECT :'v';", v=value), value)

    def test_names_come_back_unchanged(self):
        name = 'we"ird name; --'
        pg.psql(self.env, 'CREATE TABLE :"t" (x int); INSERT INTO :"t" VALUES (1);', t=name)
        self.assertEqual(pg.psql(self.env, "SELECT relname FROM pg_class WHERE relname = :'t';", t=name), name)

    def test_an_error_raises(self):
        with self.assertRaises(pg.PgError):
            pg.psql(self.env, "SELECT 1/0;")

    def test_stops_at_the_first_error(self):
        with self.assertRaises(pg.PgError):
            pg.psql(self.env, "CREATE TABLE a (x int); SELECT nonsense; CREATE TABLE b (x int);")
        self.assertEqual(pg.psql(self.env, "SELECT count(*) FROM pg_class WHERE relname = 'b';"), "0")


class Profile(unittest.TestCase):
    def setUp(self):
        self.db = helpers.fresh_db(self)
        self.env = pg.env(self.db, "memos")
        self.ask = lambda sql: pg.psql(self.env, sql)

    def test_blank_values(self):
        pg.psql(self.env, """
            CREATE TABLE t (n int, s text, v varchar(10), j jsonb, js json, b bytea);
            INSERT INTO t VALUES
              (1, 'x', 'x', '{"a": 1}', '[1]', '\\x01'),
              (NULL, NULL, NULL, NULL, NULL, NULL),
              (2, '   ', '  ', '{}', '[]', ''),
              (3, '', '', 'null', 'null', '\\x'),
              (4, ' y ', 'y', '[]', '{}', '\\x00');
        """)
        columns = pg.profile(self.ask)["t"]
        self.assertEqual(columns["rows"], 5)
        self.assertEqual({name: c["blank"] for name, c in columns["columns"].items()},
                         {"n": 1, "s": 3, "v": 3, "j": 4, "js": 4, "b": 3})
        self.assertEqual(columns["columns"]["s"]["type"], "text")
        self.assertEqual(list(columns["columns"]), ["n", "s", "v", "j", "js", "b"])     # in column order

    def test_odd_table_and_column_names(self):
        pg.psql(self.env, 'CREATE TABLE :"t" (:"c" text); INSERT INTO :"t" VALUES (NULL), (\'a\');',
                t='we"ird; name', c="sel'ect")
        self.assertEqual(pg.profile(self.ask)['we"ird; name'],
                         {"rows": 2, "columns": {"sel'ect": {"type": "text", "blank": 1}}})

    def test_no_tables(self):
        self.assertEqual(pg.profile(self.ask), {})

    def test_a_table_without_columns(self):
        pg.psql(self.env, "CREATE TABLE nothing (); INSERT INTO nothing DEFAULT VALUES;")
        self.assertEqual(pg.profile(self.ask), {"nothing": {"rows": 1, "columns": {}}})

    def test_memos(self):
        db, _ = helpers.memos_db(self)
        ask = lambda sql: pg.psql(pg.env(db, "memos"), sql)
        tables = pg.profile(ask)
        self.assertEqual(len(tables), 13)
        self.assertEqual(tables["memo"]["rows"], 13)           # 12 notes and a comment
        self.assertEqual(tables["attachment"]["rows"], 3)
        self.assertEqual(pg.facts(ask, AT), {"notes": 12, "photos": 3, "empty_notes": 0, "active_admins": 1,
                                         "newest_note_at": "2026-12-21T10:00:00Z"})

    def test_facts_ignore_future_and_comments(self):
        db, _ = helpers.memos_db(self)
        ask = lambda sql: pg.psql(pg.env(db, "memos"), sql)
        helpers.sql("""
            UPDATE memo SET created_ts = extract(epoch FROM now() + interval '3 days') WHERE content = 'note 11';
            UPDATE memo SET content = '   ' WHERE content IN ('note 10', 'note 0');      -- note 0 has a photo
            INSERT INTO attachment (uid, creator_id, filename, type) VALUES ('doc', 1, 'a.pdf', 'application/pdf');
            UPDATE "user" SET row_status = 'ARCHIVED';
        """, db)
        self.assertEqual(pg.facts(ask, AT), {"notes": 12, "photos": 3, "empty_notes": 1, "active_admins": 0,
                                         "newest_note_at": "2026-12-20T10:00:00Z"})

    def test_facts_at_the_moment_of_the_backup(self):
        db, _ = helpers.memos_db(self)
        ask = lambda sql: pg.psql(pg.env(db, "memos"), sql)
        helpers.sql("UPDATE memo SET created_ts = extract(epoch FROM timestamptz '2026-12-31T23:59:59Z') "
                    "WHERE content = 'note 1'; "
                    "UPDATE memo SET created_ts = extract(epoch FROM timestamptz '2027-01-01T00:00:01Z') "
                    "WHERE content = 'note 2';", db)
        self.assertEqual(pg.facts(ask, "2027-01-01T00:00:00Z")["newest_note_at"], "2026-12-31T23:59:59Z")
        self.assertEqual(pg.facts(ask, "2027-01-01T00:00:01Z")["newest_note_at"], "2027-01-01T00:00:01Z")
        for odd in ("now()", "2027-01-01 00:00:00", "'; DROP TABLE memo; --", None):
            with self.assertRaises(ValueError):
                pg.facts(ask, odd)

    def test_facts_of_an_emptied_app(self):
        db, _ = helpers.memos_db(self)
        helpers.sql('DELETE FROM memo_relation; DELETE FROM memo; DELETE FROM attachment;', db)
        self.assertEqual(pg.facts(lambda sql: pg.psql(pg.env(db, "memos"), sql), AT),
                         {"notes": 0, "photos": 0, "empty_notes": 0, "active_admins": 1, "newest_note_at": None})


class OneMoment(unittest.TestCase):
    def test_counts_match_the_dump_while_notes_keep_coming(self):
        db, _ = helpers.memos_db(self)
        writer = subprocess.Popen([os.path.join(os.environ["RD_TEST_PG_BIN"], "psql"), "-X", "-q", "-U", "postgres",
                                   "-d", db, "-c", """DO $$ BEGIN FOR i IN 1..200000 LOOP
                                     INSERT INTO memo (uid, creator_id, content) VALUES (md5(random()::text), 1, 'more');
                                     COMMIT; PERFORM pg_sleep(0.0005); END LOOP; END $$;"""],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(writer.wait)
        self.addCleanup(writer.kill)
        time.sleep(0.3)
        path = os.path.join(helpers.workdir(self), "memos.dump")
        taken = pg.snapshot_dump(pg.env(db, "memos"), path)
        time.sleep(0.3)
        later = int(helpers.sql("SELECT count(*) FROM memo", db))
        writer.kill()
        copy = helpers.fresh_db(self)
        helpers.restore(copy, path)
        restored = pg.profile(lambda sql: pg.psql(pg.env(copy, "memos"), sql))
        self.assertEqual(restored, taken["tables"])
        self.assertLess(taken["tables"]["memo"]["rows"], later)           # notes were added during the dump
        self.assertGreater(taken["tables"]["memo"]["rows"], 13)
        self.assertEqual(pg.facts(lambda sql: pg.psql(pg.env(copy, "memos"), sql), taken["taken_at"]), taken["facts"])
        self.assertRegex(taken["taken_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertRegex(taken["server_version"], r"^17\.\d+$")

    def test_snapshot_closes_its_pipes(self):
        db = helpers.fresh_db(self)
        with warnings.catch_warnings(record=True) as seen:
            warnings.simplefilter("always", ResourceWarning)
            with pg.Snapshot(pg.env(db, "memos")) as snapshot:
                snapshot.ask("SELECT 1;")
            proc = snapshot.proc
            del snapshot
            gc.collect()
        self.assertTrue(proc.stdin.closed and proc.stdout.closed)
        self.assertEqual([w for w in seen if issubclass(w.category, ResourceWarning)], [])

    def test_snapshot_session(self):
        db = helpers.fresh_db(self)
        helpers.sql("CREATE TABLE t (x int); INSERT INTO t VALUES (1);", db, user="memos")
        with pg.Snapshot(pg.env(db, "memos")) as snapshot:
            helpers.sql("INSERT INTO t VALUES (2);", db)
            self.assertEqual(snapshot.ask("SELECT count(*) FROM t;"), "1")      # still the moment it began
            self.assertEqual(snapshot.ask("SELECT 'a' UNION ALL SELECT 'b';"), "a\nb")
            self.assertRegex(snapshot.name, r"^[0-9A-F-]+$")
        self.assertEqual(helpers.sql("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                                     "AND pid <> pg_backend_pid()", db).strip(), "0")    # the session is closed

    def test_snapshot_error(self):
        db = helpers.fresh_db(self)
        with pg.Snapshot(pg.env(db, "memos")) as snapshot:
            with self.assertRaises(pg.PgError):
                snapshot.ask("SELECT * FROM nowhere;")

    def test_no_database(self):
        with self.assertRaises(pg.PgError):
            helpers.postgres(self)
            pg.snapshot_dump(pg.env("rd_not_there", "memos"), os.path.join(helpers.workdir(self), "x.dump"))


class Make(unittest.TestCase):
    def setUp(self):
        self.db, self.data = helpers.memos_db(self)
        helpers.use(self, {"RD_MEMOS_DATA": self.data, "RD_MEMOS": os.environ["RD_TEST_MEMOS"]})
        self.work = helpers.workdir(self)

    def members(self):
        with tarfile.open(os.path.join(self.work, "files.tar.gz")) as tar:
            return sorted(m.name for m in tar.getmembers())

    def test_only_assets(self):
        os.makedirs(os.path.join(self.data, ".thumbnail_cache"))
        for extra in (".thumbnail_cache/small.png", "memos_prod.db", "other.txt"):
            with open(os.path.join(self.data, extra), "w") as f:
                f.write("not a photo")
        manifest = backup.make(self.work, self.db)
        photos = sorted(os.listdir(os.path.join(self.data, "assets")))
        self.assertEqual(len(photos), 3)
        self.assertEqual(self.members(), ["assets"] + [f"assets/{name}" for name in photos])
        for part, name in (("dump", "memos.dump"), ("files", "files.tar.gz")):
            path = os.path.join(self.work, name)
            self.assertEqual(manifest[part], {"name": name, "bytes": os.path.getsize(path), "sha256": pg.sha256(path)})
        self.assertEqual(manifest["backup_id"], manifest["taken_at"].replace(":", ""))
        self.assertEqual((manifest["format"], manifest["app"], manifest["app_version"]), (1, "memos", "26.11.3"))
        self.assertEqual(manifest["facts"]["notes"], 12)
        self.assertEqual(manifest["tables"]["memo"]["rows"], 13)
        self.assertNotIn(self.data, json.dumps(manifest))         # the live folder would give the photo fault away

    def test_empty_assets(self):
        shutil.rmtree(os.path.join(self.data, "assets"))
        os.makedirs(os.path.join(self.data, "assets"))
        backup.make(self.work, self.db)
        self.assertEqual(self.members(), ["assets"])

    def test_no_assets_folder_yet(self):
        # Memos makes assets/ only with the first photo
        shutil.rmtree(os.path.join(self.data, "assets"))
        backup.make(self.work, self.db)
        self.assertEqual(self.members(), [])

    def test_tamper_before_hashing(self):
        def cut(path):
            with open(path, "r+b") as f:
                f.truncate(os.path.getsize(path) // 2)
        manifest = backup.make(self.work, self.db, tamper=cut)
        self.assertEqual(manifest["dump"]["sha256"], pg.sha256(os.path.join(self.work, "memos.dump")))


class Photos(unittest.TestCase):
    """Slice 4: the manifest lists every photo, read from the live folder, whatever path the database holds."""

    def setUp(self):
        self.db, self.data = helpers.memos_db(self)
        helpers.sql("UPDATE attachment SET reference = '/home/sprite/memos-data/assets/' || "
                    "substring(reference from '[^/]+$')", self.db)            # as on demo-app, not this folder
        helpers.use(self, {"RD_MEMOS_DATA": self.data, "RD_MEMOS": os.environ["RD_TEST_MEMOS"]})
        self.work = helpers.workdir(self)

    def test_every_photo(self):
        manifest = backup.make(self.work, self.db)
        rows = helpers.sql("SELECT uid, substring(reference from '[^/]+$') FROM attachment WHERE type LIKE 'image/%'",
                           self.db).split()
        files = {}
        for row in rows:
            uid, name = row.split("|")
            with open(os.path.join(self.data, "assets", name), "rb") as f:
                data = f.read()
            files[uid] = {"id": uid, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
        self.assertEqual(len(files), 3)
        self.assertEqual(sorted(manifest["photos"], key=lambda p: p["id"]), [files[u] for u in sorted(files)])
        self.assertEqual(len(manifest["photos"]), manifest["facts"]["photos"])
        self.assertNotIn(self.data, json.dumps(manifest))
        self.assertNotIn("/home/sprite/memos-data", json.dumps(manifest))   # the path would give the photo fault away

    def test_no_photos(self):
        helpers.sql("DELETE FROM attachment", self.db)
        self.assertEqual(backup.make(self.work, self.db)["photos"], [])

    def test_a_file_missing_from_the_live_folder(self):
        # never left out and never a pass: listed without size or hash, so the photo check counts it as missing
        folder = os.path.join(self.data, "assets")
        gone = sorted(os.listdir(folder))[0]
        os.unlink(os.path.join(folder, gone))
        manifest = backup.make(self.work, self.db)
        [uid] = helpers.sql(f"SELECT uid FROM attachment WHERE reference LIKE '%/{gone}'", self.db).split()
        self.assertEqual(len(manifest["photos"]), 3)
        self.assertIn({"id": uid, "bytes": None, "sha256": None}, manifest["photos"])

    def add_photo(self, uid, storage, reference, blob="NULL"):
        helpers.sql("INSERT INTO attachment (uid, creator_id, filename, blob, type, size, storage_type, reference) "
                    f"VALUES ('{uid}', 1, 'x.png', {blob}, 'image/png', 4, '{storage}', '{reference}')", self.db)

    def test_a_photo_kept_in_the_database(self):
        # Memos 26.11.3 with storage "Database" keeps storage_type '' and reference '', and the bytes in blob,
        # so they are in the dump: there is no file to list
        self.add_photo("keptInTheDatabase", "", "", blob="'\\x89504e47'::bytea")
        manifest = backup.make(self.work, self.db)
        self.assertNotIn("keptInTheDatabase", [p["id"] for p in manifest["photos"]])
        self.assertEqual(len(manifest["photos"]), 3)

    def test_a_photo_kept_elsewhere(self):
        # kept in S3: no copy in the backup at all, so it is listed, and counted as missing
        self.add_photo("keptInS3", "S3", "bucket/assets/x.png")
        manifest = backup.make(self.work, self.db)
        self.assertIn({"id": "keptInS3", "bytes": None, "sha256": None}, manifest["photos"])

    def test_a_photo_added_during_the_backup(self):
        # the list comes from the dump's own moment, not from the live database after it
        real = pg._run

        def run(command, env, stdin=None):
            done = real(command, env, stdin)
            if os.path.basename(command[0]) == "pg_dump":
                self.add_photo("addedDuringTheBackup", "LOCAL", "/home/sprite/memos-data/assets/late.png")
            return done
        with mock.patch.object(pg, "_run", run):
            manifest = backup.make(self.work, self.db)
        self.assertEqual(helpers.sql("SELECT count(*) FROM attachment WHERE uid = 'addedDuringTheBackup'",
                                     self.db).strip(), "1")
        self.assertNotIn("addedDuringTheBackup", [p["id"] for p in manifest["photos"]])
        self.assertEqual(len(manifest["photos"]), 3)


class Scrub(unittest.TestCase):
    def test_scrub(self):
        text = ("pg_restore: error: COPY failed for table \"memo\": ERROR:  duplicate key value violates unique "
                "constraint \"memo_pkey\"\nDETAIL:  Key (uid)=(secret-uid) already exists.\n"
                "CONTEXT:  COPY memo, line 3: \"3\t1\tsecret note text\"\n"
                "pg_restore: error: could not read from input file: end of file\n"
                "5\t1\tsecret copy row\n"
                "pg_restore: CONTEXT:  PL/pgSQL function f() line 2\n\tsecret continued\n"
                "ERROR:  invalid input syntax for type integer: \"secret-value\"\n"
                "warning: errors ignored on restore: 1")
        clean = pg.scrub(text)
        self.assertNotIn("secret", clean)
        self.assertIn('violates unique constraint "memo_pkey"', clean)
        self.assertIn("could not read from input file: end of file", clean)
        self.assertIn("invalid input syntax for type integer", clean)
        self.assertIn("errors ignored on restore", clean)

    def test_quoted_values_in_other_errors(self):
        for line, kept in (('ERROR:  malformed array literal: "{secret, value"', "malformed array literal"),
                           ('ERROR:  date/time field value out of range: "secret-2027-99-99"',
                            "date/time field value out of range"),
                           ('ERROR:  value "99999999999 secret" is out of range for type integer',
                            "is out of range for type integer"),
                           ('ERROR:  invalid input value for enum row_status: "secret"', "invalid input value for enum"),
                           ('pg_restore: error: COPY failed for table "memo": ERROR:  malformed array literal: '
                            '"secret" quoted "twice"', 'COPY failed for table "memo"')):
            with self.subTest(line):
                clean = pg.scrub(line)
                self.assertNotIn("secret", clean)
                self.assertIn(kept, clean)

    def test_identifiers_and_fault_words_stay(self):
        for line in ('psql: error: FATAL:  role "memos" does not exist', 'ERROR:  relation "memo" does not exist',
                     'psql: error: connection to server on socket "/tmp/.s.PGSQL.1" failed: No such file or directory',
                     'pg_restore: error: could not write to file "x": No space left on device',
                     'ERROR:  duplicate key value violates unique constraint "memo_pkey"'):
            self.assertEqual(pg.scrub(line), line)

    def test_a_value_over_several_lines(self):
        text = ('pg_restore: error: COPY failed for table "memo": ERROR:  invalid input syntax for type integer: '
                '"secret first\nsecret second\nsecret third"\n'
                "pg_restore: error: could not read from input file: end of file")
        clean = pg.scrub(text)
        self.assertNotIn("secret", clean)
        self.assertIn('COPY failed for table "memo"', clean)
        self.assertIn("could not read from input file: end of file", clean)

    def test_unindented_lines_that_go_on_from_detail_or_context(self):
        for head in ("DETAIL:  Key (content)=(secret one", "CONTEXT:  COPY memo, line 3, column content: \"secret one",
                     "psql:<stdin>:1: DETAIL:  Failing row contains (2, secret one"):
            with self.subTest(head):
                text = (f'ERROR:  duplicate key value violates unique constraint "memo_pkey"\n{head}\n'
                        "secret two) already exists.\nsecret three\n"
                        "pg_restore: warning: errors ignored on restore: 1\n"
                        "psql:<stdin>:2: ERROR:  relation \"memo\" does not exist")
                clean = pg.scrub(text)
                self.assertNotIn("secret", clean)
                self.assertIn('violates unique constraint "memo_pkey"', clean)
                self.assertIn("errors ignored on restore: 1", clean)
                self.assertIn('relation "memo" does not exist', clean)

    def test_hostile_values_over_several_lines(self):
        for value in ('"ab"cd\nsecret line"', '"secret"\nsecret line"', '"a" "b"\nsecret"', '"secret\n\nsecret"',
                      '"x""\nsecret""\nsecret"', '"\nsecret"', '"a"b"c"\nsecret "d"', '"secret" tail\nsecret"',
                      '"secret\nsecret" is out of range for type integer'):
            with self.subTest(value):
                text = f'psql:x:1: ERROR:  invalid input syntax for type uuid: {value}\nERROR:  next'
                clean = pg.scrub(text)
                self.assertNotIn("secret", clean)
                self.assertNotIn("cd", clean)
                self.assertIn("invalid input syntax for type uuid", clean)
                self.assertIn("ERROR:  next", clean)

    def test_out_of_range_keeps_only_fixed_words(self):
        self.assertEqual(pg.scrub('ERROR:  value "99999999999" is out of range for type integer'),
                         'ERROR:  value (value removed) is out of range for type integer')
        self.assertNotIn("secret", pg.scrub('ERROR:  value "1" is out of range for type secret'))

    def test_nothing_to_remove(self):
        self.assertEqual(pg.scrub('ERROR:  relation "memo" does not exist'), 'ERROR:  relation "memo" does not exist')
        self.assertEqual(pg.scrub(""), "")

    def test_errors_are_scrubbed(self):
        db = helpers.fresh_db(self)
        env = pg.env(db, "memos")
        pg.psql(env, "CREATE TABLE t (id int PRIMARY KEY, c text NOT NULL); INSERT INTO t VALUES (1, 'x');")
        for sql in ("COPY t FROM stdin;\n1\tsecret-two\n\\.\n", "COPY t FROM stdin;\nsecret-three\tx\n\\.\n",
                    "INSERT INTO t VALUES (2, NULL), (3, 'secret-four');"):
            with self.assertRaises(pg.PgError) as caught:
                pg.psql(env, sql)
            self.assertNotIn("secret", str(caught.exception), sql)
            self.assertIn("ERROR", str(caught.exception))


class Send(unittest.TestCase):
    def setUp(self):
        self.box = helpers.SmallBox(self)
        helpers.use(self, {"RD_BOX_PATIENCE_S": "1", "RD_BOX_FIRST_WAIT_S": "0.01", "RD_BOX_LONGEST_WAIT_S": "0.05"})
        self.work = helpers.workdir(self)
        for name, data in (("memos.dump", b"dump bytes"), ("files.tar.gz", b"files bytes")):
            with open(os.path.join(self.work, name), "wb") as f:
                f.write(data)
        self.manifest = {"format": 1, "backup_id": "2027-01-01T020003Z", "taken_at": "2027-01-01T02:00:03Z"}

    def uploads(self):
        return [json.loads(r[3].split(b'name="attributes"\r\n\r\n')[1].split(b"\r\n")[0])["name"]
                for r in self.box.requests if r[1].endswith("/upload/files/content")]

    def test_order(self):
        backup.send(self.work, self.manifest)
        self.assertEqual(self.uploads(), ["memos.dump", "files.tar.gz", "manifest.json"])
        folder = self.box.folder_named("restore-drill", "backups", "2027-01-01T020003Z")
        self.assertEqual(sorted(self.box.names(folder)), ["files.tar.gz", "manifest.json", "memos.dump"])
        stored = {f["name"]: f["data"] for f in self.box.files.values()}
        self.assertEqual(json.loads(stored["manifest.json"]), self.manifest)
        self.assertEqual(stored["memos.dump"], b"dump bytes")

    def test_second_upload_fails(self):
        calls = []
        original = backup.box.upload

        def upload(folder, name, data):
            calls.append(name)
            if name == "files.tar.gz":
                raise backup.box.BoxUnavailable("Box went away")
            return original(folder, name, data)
        with mock.patch.object(backup.box, "upload", upload), self.assertRaises(backup.box.BoxUnavailable):
            backup.send(self.work, self.manifest)
        self.assertEqual(calls, ["memos.dump", "files.tar.gz"])
        folder = self.box.folder_named("restore-drill", "backups", "2027-01-01T020003Z")
        self.assertNotIn("manifest.json", self.box.names(folder))

    def test_refused_by_box(self):
        self.box.script = [{"match": "/upload", "status": 403}]
        with self.assertRaises(backup.box.BoxSignin):
            backup.send(self.work, self.manifest)
        self.assertEqual(self.uploads(), ["memos.dump"])

    def test_too_big_sends_nothing(self):
        helpers.use(self, {"RD_MAX_FILE_BYTES": "10"})       # files.tar.gz is 11 bytes
        with self.assertRaises(ValueError):
            backup.send(self.work, self.manifest)
        self.assertEqual(self.box.requests, [])

    def test_same_second_again_is_never_overwritten(self):
        backup.send(self.work, self.manifest)
        with open(os.path.join(self.work, "memos.dump"), "wb") as f:
            f.write(b"other dump")
        with self.assertRaises(backup.box.BoxError):
            backup.send(self.work, dict(self.manifest, note="other"))
        stored = {f["name"]: f["data"] for f in self.box.files.values()}
        self.assertEqual(stored["memos.dump"], b"dump bytes")
        self.assertEqual(json.loads(stored["manifest.json"]), self.manifest)


class Main(unittest.TestCase):
    def setUp(self):
        self.db, self.data = helpers.memos_db(self)
        self.box = helpers.SmallBox(self)
        self.dir = helpers.workdir(self)
        helpers.use(self, {"RD_MEMOS_DATA": self.data, "RD_MEMOS": os.environ["RD_TEST_MEMOS"], "RD_MEMOS_DB": self.db,
                           "RD_BOX_PATIENCE_S": "0.3", "RD_BOX_FIRST_WAIT_S": "0.01", "RD_BOX_LONGEST_WAIT_S": "0.05",
                           "RD_APP_LOCK": os.path.join(self.dir, "app.lock")})                  # slice 4
        patcher = mock.patch.object(settings, "SPRITE_ENV", helpers.sprite_env(self.dir))
        patcher.start()
        self.addCleanup(patcher.stop)

    def main(self):
        with redirect_stdout(io.StringIO()) as out:
            code = backup.main([])
        return code, out.getvalue().splitlines()

    def test_finished(self):
        code, lines = self.main()
        self.assertEqual(code, 0)
        self.assertRegex(lines[0], r"^dump \d+ bytes, files \d+ bytes, 12 notes, 3 with photos$")
        self.assertRegex(lines[1], r"^uploaded backups/\d{4}-\d\d-\d\dT\d{6}Z \(3 files\)$")
        self.assertEqual(lines[2], "Backup finished.")
        self.assertEqual([c[0] for c in helpers.calls(self.dir)], ["keep-awake", "keep-awake"])

    def test_box_down(self):
        self.box.script = [{"match": "/upload", "status": 503}] * 1000
        code, lines = self.main()
        self.assertEqual(code, 1)
        self.assertTrue(lines[-1].startswith("Backup FAILED"), lines)
        self.assertNotIn("Backup finished.", lines)

    def test_database_missing(self):
        helpers.sql(f"DROP DATABASE {self.db} WITH (FORCE)")
        code, lines = self.main()
        self.assertEqual(code, 1)
        self.assertTrue(lines[-1].startswith("Backup FAILED"), lines)
        self.assertEqual(self.box.requests, [])


if __name__ == "__main__":
    unittest.main()
