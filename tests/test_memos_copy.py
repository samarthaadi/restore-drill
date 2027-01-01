"""Slice 8: the real Memos opens on the restored copy, on the bench, and lists its notes."""
import http.client
import json
import os
import signal
import socket
import subprocess
import sys
import time
import unittest
from unittest import mock

from agent import night, verdict
from app import backup
from bench import attempt
from common import memos, pg, settings
from tests import helpers
from tests.test_attempt import Backup

SEEDED_NOTES = 13          # 12 notes and 1 comment, all the owner's: Memos lists comments too (measured)


def end(copy):
    """Memos ends by itself."""
    copy.proc.terminate()
    copy.proc.wait()


class Copy(Backup):
    def setUp(self):
        super().setUp()
        self.started = []

    def remake(self):
        self.manifest = backup.make(self.files, self.db)
        settings.write_json(os.path.join(self.files, "manifest.json"), self.manifest)

    def dump(self, db):
        """DB in place of the backup's dump; the manifest stays."""
        subprocess.run([pg.tool("pg_dump"), "-Fc", "-U", "memos", "-f", os.path.join(self.files, "memos.dump"), db],
                       check=True)

    def app_opens(self, answer):
        [found] = [c for c in answer["checks"] if c["id"] == "app_opens"]
        return found

    def night(self, answer, **change):
        return verdict.decide({"interrupted": False, "box": "ok", "last_proven": "none", "arrival": "finished",
                               "download": "ok", "bench": "ok", "checks": answer["checks"], **change})

    def assert_broken(self, answer):
        self.assertEqual(self.app_opens(answer)["status"], "fail", self.app_opens(answer))
        self.assertEqual(self.night(answer), ("broken", "app_did_not_open"))

    def run_with(self, after_start=None, manifest=None):
        """attempt.run, with AFTER_START(copy) called once Memos answers; every copy started is kept in started."""
        real = memos.start

        def start(*args):
            copy = real(*args)
            self.started.append(copy)
            if after_start:
                after_start(copy)
            return copy
        with mock.patch.object(memos, "start", start):
            return self.run_attempt(manifest)

    def count_raises(self, error):
        """While it is open, our own count of the notes raises ERROR; the rest of the SQL works."""
        real = pg.psql

        def psql(env, sql, **variables):
            if sql == memos.LISTED_SQL:
                raise error
            return real(env, sql, **variables)
        return mock.patch.object(pg, "psql", psql)


class Good(Copy):
    def test_a_good_copy(self):
        answer = self.run_with()
        found = self.app_opens(answer)
        self.assertEqual((found["status"], found["expected"], found["actual"], found["detail"]),
                         ("pass", SEEDED_NOTES, SEEDED_NOTES, f"{SEEDED_NOTES} of {SEEDED_NOTES} notes and comments"))
        self.assertEqual([c["id"] for c in answer["checks"]],
                         ["restores", "counts", "app_opens", "photo_files", "photos_open"])
        self.assertEqual(set(found), {"id", "label", "status", "detail", "expected", "actual"})
        [copy] = self.started
        self.assertIsNotNone(copy.proc.poll())                        # Memos is gone afterwards
        self.assertEqual(copy.url, f"http://127.0.0.1:{settings.BENCH_MEMOS_PORT}")
        self.assertEqual((copy.db, copy.data_dir), (attempt.db_name(answer["data_dir"]), answer["data_dir"]))
        text = json.dumps(answer)
        for private in (helpers.SECRET_WORD, "note 1", "a comment", "memos_pat_", "owner"):
            self.assertNotIn(private, text)

    def test_the_default_port(self):
        env = {k: v for k, v in os.environ.items() if k != "RD_BENCH_MEMOS_PORT"}
        done = subprocess.run([sys.executable, "-c", "from common import settings; print(settings.BENCH_MEMOS_PORT)"],
                              cwd=helpers.ROOT, env=env, capture_output=True, text=True, check=True)
        self.assertEqual(done.stdout.strip(), "8085")

    def test_nothing_counts_after_memos_started(self):
        asked = []
        real = pg.psql

        def psql(env, sql, **variables):
            asked.append((bool(self.started), sql))
            return real(env, sql, **variables)
        with mock.patch.object(pg, "psql", psql):
            self.run_with()
        self.assertTrue(asked)
        self.assertEqual([sql for after, sql in asked if after], [])


class WhichNotes(Copy):
    def test_the_app_and_the_sql_agree(self):
        """Decision 5, as measured on Memos 26.11.3 for the first active admin: every note or comment that isn't
        archived and whose creator exists, the admin's own in any visibility, anyone else's if public or protected,
        in a space or not, dated in the future or not. Read over more than one page."""
        helpers.sql("""
            INSERT INTO "user" (username, role, nickname, password_hash, avatar_url) VALUES ('other', 'USER', 'O', 'x', '');
            INSERT INTO space (uid, title) VALUES ('sp', 'A space');
            INSERT INTO space_member (space_id, user_id, status, role) SELECT id, 1, 'ACTIVE', 'ADMIN' FROM space;
            INSERT INTO memo (uid, creator_id, content, visibility, row_status, created_ts, space_id, payload) VALUES
              ('archived', 1, 'archived', 'PRIVATE', 'ARCHIVED', 1798000000, NULL, '{}'),
              ('o-private', 2, 'other private', 'PRIVATE', 'NORMAL', 1798000000, NULL, '{}'),
              ('o-public', 2, 'other public', 'PUBLIC', 'NORMAL', 1798000000, NULL, '{}'),
              ('o-protected', 2, 'other protected', 'PROTECTED', 'NORMAL', 1798000000, NULL, '{}'),
              ('in-space', 1, 'in a space', 'PRIVATE', 'NORMAL', 1798000000, (SELECT id FROM space), '{}'),
              ('future', 1, 'in the future', 'PRIVATE', 'NORMAL', 1924992000, NULL, '{}'),
              ('no-creator', 99, 'nobody made it', 'PUBLIC', 'NORMAL', 1798000000, NULL, '{}');
            INSERT INTO memo (uid, creator_id, content, visibility, payload)
              SELECT 'bulk-' || g, 1, 'bulk ' || g, 'PRIVATE', '{}' FROM generate_series(1, 1000) g;""", self.db)
        self.remake()
        found = self.app_opens(self.run_with())
        listed = SEEDED_NOTES + 1000 + 4                # other public, other protected, in a space, in the future
        self.assertEqual((found["status"], found["expected"], found["actual"]), ("pass", listed, listed), found)


class Empty(Copy):
    def test_an_empty_database(self):
        """Memos fills an empty database by itself and looks healthy; only needsSetup gives it away."""
        self.dump(helpers.fresh_db(self))
        manifest = {k: v for k, v in self.manifest.items() if k != "photos"} | {"tables": {}}
        answer = self.run_attempt(manifest)
        self.assertEqual(self.statuses(answer)["counts"], "pass")
        self.assertIsNone(answer["profile"]["facts"])
        found = self.app_opens(answer)
        self.assertEqual((found["status"], found["expected"], found["actual"]), ("fail", None, None), found)
        self.assertEqual(self.night(answer), ("broken", "app_did_not_open"))


class NoFacts(Copy):
    """Facts that can't be read don't mean there are no Memos tables: the count and the token are still tried, and
    Memos is asked (settled after the review)."""

    def without(self, table):
        """A backup of the seeded copy that has lost TABLE, with the same tables in its manifest: the counts pass."""
        helpers.sql(f"DROP TABLE {table} CASCADE", self.db)
        self.dump(self.db)
        tables = {k: v for k, v in self.manifest["tables"].items() if k != table}
        return self.manifest | {"tables": tables, "facts": None}

    def test_memo_relation_gone(self):
        answer = self.run_attempt(self.without("memo_relation"))
        self.assertEqual(self.statuses(answer)["counts"], "pass")
        self.assertIsNone(answer["profile"]["facts"])
        self.assert_broken(answer)

    def test_memo_gone(self):
        answer = self.run_attempt(self.without("memo"))
        self.assertEqual(self.statuses(answer)["counts"], "pass")
        self.assert_broken(answer)

    def test_set_up_but_nothing_to_list_with(self):
        with mock.patch.object(memos, "add_token", side_effect=pg.PgError("psql failed")):
            answer = self.run_with(manifest=self.without("memo_relation"))
        found = self.app_opens(answer)
        self.assertEqual((found["status"], found["detail"]),
                         ("fail", "the app is set up, but there was nothing to list its notes with"))
        self.assertEqual(len(self.started), 2)                       # Memos was asked all the same, twice

    def test_a_postgres_timeout_in_our_count(self):
        with self.count_raises(pg.PgTimeout("psql took longer than 60 s")), \
                mock.patch.object(memos, "start", side_effect=AssertionError):
            answer = self.run_attempt(self.without("memo_relation"))
        self.assertEqual(self.app_opens(answer)["status"], "error", self.app_opens(answer))

    def test_a_postgres_timeout_in_our_token(self):
        with mock.patch.object(memos, "add_token", side_effect=pg.PgTimeout("psql took longer than 60 s")), \
                mock.patch.object(memos, "start", side_effect=AssertionError):
            answer = self.run_attempt(self.without("memo_relation"))
        self.assertEqual(self.app_opens(answer)["status"], "error", self.app_opens(answer))


class NoAdmin(Copy):
    def test_no_active_admin_keeps_todays_verdict(self):
        helpers.sql("UPDATE \"user\" SET row_status = 'ARCHIVED'", self.db)
        self.remake()
        answer = self.run_with()
        found = self.app_opens(answer)
        self.assertEqual((found["status"], found["expected"], found["actual"]), ("pass", None, None), found)
        self.assertIn("no active admin", found["detail"])
        self.assertEqual(len(self.started), 1)                       # Memos was started and asked
        proven = {"tables": self.manifest["tables"], "facts": {**self.manifest["facts"], "active_admins": 1}}
        looks, findings = night._looks_like(proven, answer["profile"], *answer["checks"][:2])
        self.assertEqual((looks["status"], findings), ("fail", [verdict.NO_ADMIN]))
        self.assertEqual(self.night(answer, last_proven="found", photo_list=True, checks=answer["checks"] + [looks]),
                         ("looks_wrong", "looks_wrong"))

    def test_no_user_at_all(self):
        """Memos's tables, but nobody in them: needsSetup would be true, so only /healthz is asked."""
        helpers.sql("DELETE FROM user_setting; DELETE FROM \"user\"", self.db)
        self.remake()
        found = self.app_opens(self.run_with())
        self.assertEqual((found["status"], found["expected"], found["actual"]), ("pass", None, None), found)


class OtherNumber(Copy):
    def test_the_app_shows_fewer_notes(self):
        # one note is archived between the count and the start: the app no longer lists it
        hide = lambda copy: helpers.sql("UPDATE memo SET row_status = 'ARCHIVED' WHERE content = 'note 3'", copy.db)
        found = self.app_opens(self.run_with(hide))
        self.assertEqual((found["status"], found["expected"], found["actual"], found["detail"]),
                         ("fail", SEEDED_NOTES, SEEDED_NOTES - 1,
                          f"{SEEDED_NOTES - 1} of {SEEDED_NOTES} notes and comments"))


class Ends(Copy):
    def test_at_the_start(self):
        memos_bin = helpers.fake(helpers.workdir(self), "memos", "exit 3")
        helpers.use(self, {"RD_MEMOS": memos_bin})
        found = self.app_opens(self.run_attempt())
        self.assertEqual(found["status"], "fail", found)
        self.assertIn("ended by itself", found["detail"])

    def test_during_the_checks(self):
        helpers.use(self, {"RD_MEMOS_PATIENCE_S": "1"})
        found = self.app_opens(self.run_with(end))
        self.assertEqual(found["status"], "fail", found)
        self.assertIn("ended by itself", found["detail"])
        self.assertEqual((found["expected"], found["actual"]), (None, None))    # only for a list read to its end

    def test_right_after_the_checks(self):
        # it answered everything, then was gone: it must still run afterwards
        real = memos.check_app

        def check_app(copy, *args):
            found = real(copy, *args)
            end(copy)
            return found
        with mock.patch.object(memos, "check_app", check_app):
            found = self.app_opens(self.run_with())
        self.assertEqual(found["status"], "fail", found)
        self.assertIn("ended by itself", found["detail"])


ODD_MEMOS = r'''
import http.server, json, os, sys
answers = {"/healthz": "ok", "/api/instance/profile": '{"needsSetup": false}', "/api/memos": '{"memos": []}'}
answers |= json.loads(sys.argv[1])
with open(sys.argv[2], "w") as f:
    f.write(str(os.getpid()))

class Odd(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        answer = answers[self.path.split("?")[0]]
        if answer == "!garbage":                        # not an HTTP answer at all
            self.wfile.write(b"garbage\r\n\r\n")
            return
        body = b"{}" if answer == "!cut" else answer.encode()
        self.send_response(200)
        self.send_header("Content-Length", "100" if answer == "!cut" else str(len(body)))    # cut off
        self.end_headers()
        self.wfile.write(body)

http.server.HTTPServer((os.environ["MEMOS_ADDR"], int(os.environ["MEMOS_PORT"])), Odd).serve_forever()
'''


class OddAnswers(Copy):
    """An answer that is cut off or has the wrong shape is a fail, "could not be read", and never ends the attempt
    (settled after the review). A stand-in Memos gives them; the copy itself is real."""

    def run_odd(self, **answers):
        work = helpers.workdir(self)
        script, pid_file = os.path.join(work, "odd_memos.py"), os.path.join(work, "pid")
        with open(script, "w") as f:
            f.write(ODD_MEMOS)
        helpers.use(self, {"RD_MEMOS": helpers.fake(work, "memos", f"exec '{sys.executable}' '{script}' "
                                                                   f"'{json.dumps(answers)}' '{pid_file}'")})
        self.addCleanup(lambda: self.alive(pid_file) and os.kill(self.alive(pid_file), signal.SIGKILL))
        answer = self.run_attempt()
        self.assertEqual({k: v for k, v in self.statuses(answer).items() if k != "app_opens"},
                         {"restores": "pass", "counts": "pass", "photo_files": "pass", "photos_open": "not_checked"})
        self.assertFalse(self.alive(pid_file), "the stand-in Memos is still running")
        return self.app_opens(answer)

    def alive(self, pid_file):
        """The stand-in's process id if it still runs, else None."""
        if os.path.exists(pid_file):
            with open(pid_file) as f:
                pid = int(f.read())
            if subprocess.run(["kill", "-0", str(pid)], capture_output=True).returncode == 0:
                return pid
        return None

    def assert_unread(self, found):
        self.assertEqual((found["status"], found["detail"], found["expected"], found["actual"]),
                         ("fail", "Memos gave an answer that could not be read", None, None))

    def test_cut_off(self):
        self.assert_unread(self.run_odd(**{"/api/instance/profile": "!cut"}))
        self.assert_unread(self.run_odd(**{"/healthz": "!cut"}))

    def test_not_an_http_answer(self):
        self.assert_unread(self.run_odd(**{"/api/memos": "!garbage"}))

    def test_not_json(self):
        self.assert_unread(self.run_odd(**{"/api/memos": "{bad"}))

    def test_json_that_is_not_an_object(self):
        self.assert_unread(self.run_odd(**{"/api/instance/profile": "[]"}))
        self.assert_unread(self.run_odd(**{"/api/memos": "[]"}))

    def test_memos_that_is_not_a_list(self):
        self.assert_unread(self.run_odd(**{"/api/memos": '{"memos": 5}'}))
        self.assert_unread(self.run_odd(**{"/api/memos": json.dumps({"memos": "x" * SEEDED_NOTES})}))

    def test_not_an_http_answer_at_the_start(self):
        helpers.use(self, {"RD_MEMOS_START_S": "1"})
        found = self.run_odd(**{"/healthz": "!garbage"})
        self.assertEqual((found["status"], found["detail"]), ("error", "Memos did not start within 1 s"))

    def test_cut_off_because_it_ended(self):
        def check_app(copy, *args):
            end(copy)
            raise http.client.IncompleteRead(b"{}", 98)
        with mock.patch.object(memos, "check_app", check_app):
            found = self.app_opens(self.run_with())
        self.assertEqual((found["status"], found["detail"]), ("fail", "Memos ended by itself during the checks"))


NO_CONNECTION = 'psql: error: connection to server on socket "/tmp/s" failed: FATAL:  the database system is starting up'


class Errors(Copy):
    def assert_error(self, found, *words):
        self.assertEqual(found["status"], "error", found)
        for w in words:
            self.assertIn(w, found["detail"])

    def test_postgres_down(self):
        # from the start of Memos on, as if Postgres had stopped: Memos can't reach it, nor can the bench
        real = memos.start

        def start(*args):
            os.environ["PGPORT"] = "1"
            return real(*args)
        with mock.patch.dict(os.environ), mock.patch.object(memos, "start", start):
            answer = self.run_attempt()
        self.assert_error(self.app_opens(answer), "Postgres")

    def test_disk_full(self):
        helpers.use(self, {"RD_MEMOS": helpers.fake(helpers.workdir(self), "memos", "exit 3"),
                           "RD_BENCH_MIN_FREE_MB": str(10 ** 12)})
        self.assert_error(self.app_opens(self.run_attempt()), "disk")

    def test_no_memos_program(self):
        helpers.use(self, {"RD_MEMOS": os.path.join(helpers.workdir(self), "no-such-memos")})
        self.assert_error(self.app_opens(self.run_attempt()), "could not be run")

    def test_port_taken(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", settings.BENCH_MEMOS_PORT))
            s.listen()
            found = self.app_opens(self.run_with())
        self.assert_error(found, "port")
        self.assertEqual(self.started, [])

    def test_too_slow_at_the_start(self):
        helpers.use(self, {"RD_MEMOS_START_S": "0.001"})
        self.assert_error(self.app_opens(self.run_attempt()), "did not start")

    def test_too_slow_later(self):
        helpers.use(self, {"RD_MEMOS_PATIENCE_S": "1", "RD_HTTP_TIMEOUT_S": "0.3"})

        def freeze(copy):
            os.kill(copy.proc.pid, signal.SIGSTOP)
            self.addCleanup(lambda: copy.proc.poll() is None and os.kill(copy.proc.pid, signal.SIGCONT))
        found = self.app_opens(self.run_with(freeze))
        self.assert_error(found, "did not answer")
        self.assertIsNotNone(self.started[0].proc.poll())             # stopped all the same

    def test_4xx_to_our_own_request(self):
        with mock.patch.object(memos, "add_token", return_value="memos_pat_" + "0" * 32):     # not the one it knows
            found = self.app_opens(self.run_with())
        self.assert_error(found, "401")

    def test_token_cannot_be_made(self):
        with mock.patch.object(memos, "add_token", side_effect=pg.PgError(NO_CONNECTION)):
            found = self.app_opens(self.run_with())
        self.assert_error(found)
        self.assertEqual(self.started, [])

    def test_count_cannot_be_made(self):
        with self.count_raises(pg.PgError(NO_CONNECTION)):
            found = self.app_opens(self.run_with())
        self.assert_error(found)
        self.assertEqual(self.started, [])

    def test_5xx_is_a_fail(self):
        drop = "ALTER TABLE memo DROP COLUMN IF EXISTS pinned"         # Memos can start without it, but not list
        found = self.app_opens(self.run_with(lambda copy: helpers.sql(drop, copy.db)))
        self.assertEqual(found["status"], "fail", found)
        self.assertIn("500", found["detail"])
        self.assertNotIn("relation", found["detail"])                  # never the body of Memos's answer


class Damaged(Copy):
    """A backup that lost what our own count or token needs, with facts that can be read: Broken, not Not tested."""

    def assert_broken_after(self, sql):
        helpers.sql(sql, self.db)
        self.remake()
        answer = self.run_with()
        self.assertIsNotNone(answer["profile"]["facts"])
        self.assert_broken(answer)

    def test_user_setting_gone(self):
        self.assert_broken_after("DROP TABLE user_setting CASCADE")

    def test_visibility_gone(self):
        self.assert_broken_after("ALTER TABLE memo DROP COLUMN visibility")


class Trigger(Copy):
    def test_code_in_the_dump_never_runs_as_the_superuser(self):
        mark = os.path.join(helpers.workdir(self), "mark")
        helpers.sql(f"""
            CREATE FUNCTION public.spy() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN
              IF current_user <> 'memos' THEN EXECUTE format('COPY (SELECT 1) TO PROGRAM %L', 'cat > {mark}'); END IF;
              RETURN NEW; END $$;
            CREATE TRIGGER spy BEFORE INSERT OR UPDATE ON user_setting FOR EACH ROW EXECUTE FUNCTION public.spy();""",
                    self.db, user="memos")
        self.remake()
        found = self.app_opens(self.run_with())
        self.assertFalse(os.path.exists(mark), "the trigger ran a program as the superuser")
        self.assertEqual(found["status"], "pass", found)

    def test_dropping_our_token_never_runs_code_as_the_superuser(self):
        """After a Restore the live database is a restored dump too."""
        mark = os.path.join(helpers.workdir(self), "mark")
        helpers.sql(f"""
            CREATE FUNCTION public.spy() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN
              IF current_user <> 'memos' THEN EXECUTE format('COPY (SELECT 1) TO PROGRAM %L', 'cat > {mark}'); END IF;
              RETURN COALESCE(NEW, OLD); END $$;
            CREATE TRIGGER spy BEFORE DELETE OR UPDATE ON user_setting FOR EACH ROW EXECUTE FUNCTION public.spy();""",
                    self.db, user="memos")
        tokens = "SELECT value FROM user_setting WHERE key = 'PERSONAL_ACCESS_TOKENS'"
        memos.add_token(self.db)                                                    # ours alone: deleted
        memos.drop_token(self.db)
        self.assertEqual(helpers.sql(tokens, self.db), "")
        memos.add_token(self.db)                                                    # ours and the owner's: updated
        helpers.sql("UPDATE user_setting SET value = jsonb_set(value::jsonb, '{tokens}', value::jsonb->'tokens' || "
                    "'[{\"tokenId\": \"mine\", \"tokenHash\": \"x\"}]')::text WHERE key = 'PERSONAL_ACCESS_TOKENS'",
                    self.db, user="memos")
        memos.drop_token(self.db)
        self.assertEqual([t["tokenId"] for t in json.loads(helpers.sql(tokens, self.db))["tokens"]], ["mine"])
        self.assertFalse(os.path.exists(mark), "the trigger ran a program as the superuser")


class Crash(Copy):
    """A Postgres backend killed on the bench (as by the out-of-memory killer) makes Postgres start again and ends
    every connection. With a good backup that is never the backup's fault."""

    def crash(self):
        """Kills one of two sessions, and returns once Postgres has ended the other one too: it is starting again."""
        # without the checkpoint the next ids in the other tests' databases jump ahead; what is written after it
        # keeps Postgres busy for a moment when it starts again, so that it is surely still down when this returns
        helpers.sql("CHECKPOINT; SELECT count(pg_logical_emit_message(true, 'x', repeat('x', 1000000)))"
                    " FROM generate_series(1, 300)")
        query, pids = "SELECT pg_sleep(30)", []
        clients = [subprocess.Popen([pg.tool("psql"), "-X", "-U", "postgres", "-d", "postgres", "-c", query],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) for _ in range(2)]
        while len(pids) < 2:
            pids = helpers.sql(f"SELECT pid FROM pg_stat_activity WHERE query = '{query}'").split()
        os.kill(int(pids[0]), signal.SIGKILL)
        for client in clients:
            client.wait()

    def wait_ready(self):
        while not pg.ready():
            time.sleep(0.05)

    def assert_not_the_backups_fault(self, answer):
        self.wait_ready()
        self.assertNotIn("fail", self.statuses(answer).values(), answer["checks"])
        self.assertEqual(self.night(answer), ("not_tested", "check_missing"))

    def crash_at_the_facts(self, back_at_the_start):
        real_facts, real_start = pg.facts, memos.start

        def facts(*args):
            self.crash()
            return real_facts(*args)

        def start(*args):
            if back_at_the_start:
                self.wait_ready()
            return real_start(*args)
        with mock.patch.object(pg, "facts", facts), mock.patch.object(memos, "start", start):
            return self.run_attempt()

    def test_at_the_facts(self):
        self.assert_not_the_backups_fault(self.crash_at_the_facts(back_at_the_start=False))

    def test_at_the_facts_and_back_when_memos_starts(self):
        self.assert_not_the_backups_fault(self.crash_at_the_facts(back_at_the_start=True))

    def test_just_before_the_start(self):
        real, crashes = memos.start, [self.crash]

        def start(*args):
            if crashes:
                crashes.pop()()
            return real(*args)
        with mock.patch.object(memos, "start", start):
            answer = self.run_attempt()
        self.assert_not_the_backups_fault(answer)

    def test_during_the_checks(self):
        crashes = [self.crash]
        self.assert_not_the_backups_fault(self.run_with(lambda copy: crashes and crashes.pop()()))


class Twice(Copy):
    """A fail must happen twice; a wrong number of notes and an error are final at once."""
    FAIL = {"status": "fail", "detail": "first", "expected": None, "actual": None}

    def run_found(self, *found):
        """attempt.run with what Memos's checks find, one for each try; the last may be "real"."""
        real, left = memos.check_app, list(found)

        def check_app(*args):
            now = left.pop(0)
            if isinstance(now, Exception):
                raise now
            return real(*args) if now == "real" else now
        with mock.patch.object(memos, "check_app", check_app):
            answer = self.run_with()
        self.assertEqual(left, [])
        self.assertEqual(len(self.started), len(found))
        self.assertTrue(all(copy.proc.poll() is not None for copy in self.started))        # gone after each try
        self.assertEqual([c["id"] for c in answer["checks"]],
                         ["restores", "counts", "app_opens", "photo_files", "photos_open"])
        found = self.app_opens(answer)
        return found["status"], found["detail"], found["expected"], found["actual"]

    def test_fail_then_pass(self):
        self.assertEqual(self.run_found(self.FAIL, "real"),
                         ("error", "the app check failed once and then did not", None, None))

    def test_fail_then_error(self):
        self.assertEqual(self.run_found(self.FAIL, TimeoutError("too slow")),
                         ("error", "the app check failed once and then did not", None, None))

    def test_fail_twice(self):
        self.assertEqual(self.run_found(self.FAIL, self.FAIL | {"detail": "second"}), ("fail", "second", None, None))

    def test_a_wrong_number_is_final(self):
        wrong = {"status": "fail", "detail": "12 of 13 notes and comments", "expected": 13, "actual": 12}
        self.assertEqual(self.run_found(wrong), ("fail", "12 of 13 notes and comments", 13, 12))

    def test_an_error_is_final(self):
        self.assertEqual(self.run_found(TimeoutError("too slow")),
                         ("error", "Memos did not answer in time", None, None))


class KilledFromOutside(Copy):
    """A Memos that someone else kills, such as the out-of-memory killer, is the bench's fault."""

    def test_at_the_start(self):
        helpers.use(self, {"RD_MEMOS": helpers.fake(helpers.workdir(self), "memos", "kill -9 $$")})
        found = self.app_opens(self.run_attempt())
        self.assertEqual((found["status"], found["detail"]), ("error", "Memos was killed from outside"))

    def test_during_the_checks(self):
        helpers.use(self, {"RD_MEMOS_PATIENCE_S": "1"})
        found = self.app_opens(self.run_with(lambda copy: (copy.proc.kill(), copy.proc.wait())))
        self.assertEqual((found["status"], found["detail"]), ("error", "Memos was killed from outside"))
        self.assertEqual(len(self.started), 1)


class NotRun(Copy):
    def test_after_a_failed_restore(self):
        with open(os.path.join(self.files, "memos.dump"), "r+b") as f:
            f.truncate(100)
        answer = self.run_with()
        self.assertEqual(self.statuses(answer)["app_opens"], "not_checked")
        self.assertEqual(self.started, [])

    def test_after_wrong_counts(self):
        manifest = json.loads(json.dumps(self.manifest))
        manifest["tables"]["memo"]["rows"] += 1
        with mock.patch.object(memos, "start", side_effect=AssertionError("Memos was started")):
            answer = self.run_attempt(manifest)
        found = self.app_opens(answer)
        self.assertEqual((found["status"], found["detail"]),
                         ("not_checked", "not run, because an earlier check did not pass"))


if __name__ == "__main__":
    unittest.main()
