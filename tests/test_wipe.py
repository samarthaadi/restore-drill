import io
import json
import os
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from agent import bench_client, ledger
from common import settings
from tests import helpers


class Bench(unittest.TestCase):
    """A fake bench and a stand-in sprite-env, with short waits."""

    def setUp(self):
        self.dir = helpers.workdir(self)
        self.bench = helpers.FakeBench(self)
        self.write("bench", self.bench.url)
        helpers.use(self, {"RD_BENCH_URL": self.bench.url, "RD_POLL_S": "0.02", "RD_HTTP_TIMEOUT_S": "0.5",
                           "RD_WAKE_PATIENCE_S": "1", "RD_WIPE_PATIENCE_S": "0.5", "RD_RESTORE_TIMEOUT_S": "1"})
        patcher = mock.patch.object(settings, "SPRITE_ENV", helpers.sprite_env(self.dir))
        patcher.start()
        self.addCleanup(patcher.stop)

    def write(self, name, text):
        with open(os.path.join(self.dir, name), "w") as f:
            f.write(text)

    def wipe(self):
        with redirect_stdout(io.StringIO()) as out:
            try:
                return bench_client.wipe("v1")
            finally:
                self.output = out.getvalue()


class Wipe(Bench):
    def test_good_wipe(self):
        record = self.wipe()
        self.assertEqual({k: record[k] for k in ("new_instance", "marker_gone", "leftovers")},
                         {"new_instance": True, "marker_gone": True, "leftovers": 0})
        self.assertIsInstance(record["seconds"], float)
        self.assertEqual(helpers.calls(self.dir), [["sprite", "restore", "drill-bench", "v1"]])

    def test_asleep_at_first(self):
        self.bench.stop()
        timer = threading.Timer(0.2, self.bench.start)      # several refused connections first
        timer.start()
        self.addCleanup(timer.cancel)
        self.assertEqual(bench_client.wake()["instance"], "aaaaaaaaaaaa")

    def test_one_try_hangs(self):
        self.bench.hang_s = 3
        began = time.monotonic()
        self.assertEqual(bench_client.wake()["instance"], "aaaaaaaaaaaa")
        self.assertLess(time.monotonic() - began, 2)

    def test_never_answers(self):
        self.bench.stop()
        began = time.monotonic()
        with self.assertRaises(bench_client.WipeNotProven):
            self.wipe()
        self.assertLess(time.monotonic() - began, 3)
        self.assertEqual(helpers.calls(self.dir), [])          # nothing restored

    def test_marker_never_set(self):
        self.bench.marker_sticks = False                       # /dirty answers 204, but dirty stays false
        with self.assertRaises(bench_client.WipeNotProven):
            self.wipe()
        self.assertEqual(helpers.calls(self.dir), [])

    def test_restore_fails(self):
        self.write("restore", "fail")
        with self.assertRaises(bench_client.WipeNotProven) as caught:
            self.wipe()
        self.assertIn("checkpoint_not_found", str(caught.exception))

    def test_restore_hangs(self):
        self.write("restore", "hang")
        began = time.monotonic()
        with self.assertRaises(bench_client.WipeNotProven):
            self.wipe()
        self.assertLess(time.monotonic() - began, 4)

    def test_old_process_answers_once(self):
        self.bench.script = [{"instance": "aaaaaaaaaaaa", "dirty": True}]
        self.assertTrue(self.wipe()["new_instance"])

    def test_no_answer_while_it_restarts(self):
        self.bench.script = [{"drop": True}, {"drop": True}]
        self.assertTrue(self.wipe()["new_instance"])

    def not_wiped(self, change, words):
        self.bench.after_restore = change
        with self.assertRaises(bench_client.WipeNotProven) as caught:
            self.wipe()
        self.assertIn(words, str(caught.exception))

    def test_same_instance(self):
        self.not_wiped({"instance": "aaaaaaaaaaaa"}, "new instance")

    def test_marker_still_there(self):
        self.not_wiped({"dirty": True}, "marker gone")

    def test_leftovers(self):
        self.not_wiped({"leftovers": 1}, "leftovers 0")

    def test_leftovers_unknown(self):
        self.not_wiped({"leftovers": -1}, "leftovers 0")

    def test_postgres_not_up(self):
        self.not_wiped({"postgres": False}, "postgres true")

    def test_spread_over_two_answers(self):
        # each condition holds in some answer, but never all in one
        self.bench.script = [{"dirty": True}, {"instance": "aaaaaaaaaaaa"}, {"leftovers": 1}, {"postgres": False}] * 200
        with self.assertRaises(bench_client.WipeNotProven):
            self.wipe()

    def test_cut_off_answers(self):
        self.bench.cut = 1
        self.assertEqual(bench_client.wake()["instance"], "aaaaaaaaaaaa")
        self.bench.script = [{"cut": True}, {"cut": True}]
        self.assertTrue(self.wipe()["new_instance"])

    def test_cut_off_marker_answer(self):
        self.bench.cut_dirty = True
        with self.assertRaises(bench_client.WipeNotProven):
            self.wipe()

    def test_empty_instance_is_not_new(self):
        self.not_wiped({"instance": ""}, "a new instance")

    def test_odd_answers_are_retried(self):
        self.bench.odd = ["[1]", "{}", '{"instance": "aaaaaaaaaaaa"}', "null"]
        self.assertEqual(bench_client.wake()["instance"], "aaaaaaaaaaaa")
        self.assertEqual(self.bench.odd, [])
        self.bench.script = [{"drop": True}]
        before_restore = self.bench.restores
        record = self.wipe()
        self.assertTrue(record["new_instance"])
        self.assertEqual(self.bench.restores, before_restore + 1)

    def test_odd_answers_after_the_restore(self):
        def restore_then_odd(checkpoint):
            original(checkpoint)
            self.bench.odd = ["[1]", "{}", '"text"'] * 3
        original = bench_client._restore
        with mock.patch.object(bench_client, "_restore", restore_then_odd):
            self.assertTrue(self.wipe()["new_instance"])


class Prove(Bench):
    def setUp(self):
        super().setUp()
        helpers.use(self, {"RD_BASE": os.path.join(self.dir, "rd-data")})
        settings.write_json(settings.config_path(), {"clean_checkpoint": "v1"})

    def prove(self, *args):
        with redirect_stdout(io.StringIO()) as out:
            code = bench_client.main(["prove", *args])
        self.lines = out.getvalue().splitlines()
        return code

    def runs(self):
        folder = os.path.join(settings.BASE, "runs")
        runs = []
        for name in sorted(os.listdir(folder)):
            with open(os.path.join(folder, name)) as f:
                runs.append(json.load(f))
        return runs

    def test_proven(self):
        self.assertEqual(self.prove(), 0)
        self.assertEqual([line.split()[0] for line in self.lines], ["awake", "marked", "wiped", "isolated"])
        self.assertEqual(self.lines[0], "awake       instance aaaaaaaaaaaa")
        self.assertRegex(self.lines[2], r"^wiped       new instance [0-9a-f]{12}, "
                                        r"marker gone, leftovers 0, postgres true +\d+\.\d s$")
        self.assertEqual(self.lines[3], "isolated    internet blocked, connections 0")
        [run] = self.runs()
        self.assertEqual((run["kind"], run["state"]), ("wipe_check", "done"))
        self.assertEqual(run["attempts"][0]["isolation"], {"internet": "blocked", "connections": 0})
        self.assertTrue(run["attempts"][0]["wipe"]["marker_gone"])

    def test_no_clean_checkpoint(self):
        settings.write_json(settings.config_path(), {"timezone": "UTC"})
        self.assertEqual(self.prove(), 1)
        self.assertIn("clean_checkpoint", "\n".join(self.lines))
        self.assertEqual([c for c in helpers.calls(self.dir) if c[0] == "sprite"], [])
        self.assertEqual(self.bench.restores, 0)

    def not_isolated(self, change):
        self.bench.after_restore = change
        self.assertEqual(self.prove(), 1)
        [run] = self.runs()
        self.assertEqual((run["state"], run["verdict"], run["reason"]), ("done", "not_tested", "bench_not_isolated"))

    def test_internet_open(self):
        self.not_isolated({"internet": "open"})

    def test_one_connection(self):
        self.not_isolated({"connections": 1})

    def test_connections_unreadable(self):
        self.not_isolated({"connections": -1})

    def test_pretend_no_wipe(self):
        self.assertEqual(self.prove("--pretend", "no_wipe"), 1)
        [run] = self.runs()
        self.assertEqual((run["state"], run["verdict"], run["reason"]), ("done", "not_tested", "wipe_not_proven"))
        self.assertEqual(run["planted"], "no_wipe")
        self.assertEqual([c for c in helpers.calls(self.dir) if c[0] == "sprite"], [])     # only the restore is skipped
        self.assertTrue(self.bench.state["dirty"])                                          # the marker was set

    def test_unknown_pretend(self):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as caught:
            self.prove("--pretend", "everything_fine")
        self.assertEqual(caught.exception.code, 2)
        self.assertFalse(os.path.exists(os.path.join(settings.BASE, "runs")))
        self.assertEqual(helpers.calls(self.dir), [])

    def test_not_while_a_drill_runs(self):
        with ledger.lock():
            self.assertEqual(self.prove(), 1)
        self.assertIn("another drill is running", "\n".join(self.lines))
        self.assertFalse(os.path.exists(os.path.join(settings.BASE, "runs")))
        self.assertEqual((self.bench.restores, [c for c in helpers.calls(self.dir) if c[0] == "sprite"]), (0, []))

    def test_crash_is_recorded(self):
        self.assertEqual(self.prove(), 0)
        with mock.patch.object(bench_client, "wake", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                self.prove()
        newest = ledger.latest(["wipe_check"])
        self.assertEqual((newest["state"], newest["verdict"], newest["reason"]), ("done", "not_tested", "interrupted"))
        self.assertEqual(len(self.runs()), 2)

    def test_bench_goes_quiet_after_the_proof(self):
        self.bench.script = [{}] + [{"drop": True}] * 500     # one good answer after the restore, then silence
        self.assertEqual(self.prove(), 0)
        [run] = self.runs()
        self.assertEqual(run["reason"], "ok")
        self.assertEqual(run["attempts"][0]["isolation"], {"internet": "blocked", "connections": 0})

    def test_no_isolation_answer(self):
        self.bench.after_restore = {"internet": None}
        self.assertEqual(self.prove(), 1)
        [run] = self.runs()
        self.assertEqual((run["reason"], run["attempts"][0]["isolation"]), ("bench_not_isolated", None))
