import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr
from io import StringIO
from unittest import mock

from common import settings
from tests import helpers


class Stamp(unittest.TestCase):
    def test_utc(self):
        when = dt.datetime(2027, 1, 1, 2, 0, 3, tzinfo=dt.timezone.utc)
        self.assertEqual(settings.stamp(when), "2027-01-01T020003Z")

    def test_other_zone(self):
        india = dt.timezone(dt.timedelta(hours=5, minutes=30))
        self.assertEqual(settings.stamp(dt.datetime(2027, 1, 1, 7, 30, 3, tzinfo=india)), "2027-01-01T020003Z")

    def test_no_zone(self):
        with self.assertRaises(ValueError):
            settings.stamp(dt.datetime(2027, 1, 1, 2, 0, 3))


def python(code, **env):
    """Runs code in a fresh Python with these RD_ settings, and gives what it printed."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("RD_")} | env
    return subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True).stdout


class Overrides(unittest.TestCase):
    def test_base(self):
        code = "from common import settings; print(settings.BASE)"
        self.assertEqual(python(code), "/home/sprite/rd-data\n")
        self.assertEqual(python(code, RD_BASE="/tmp/elsewhere"), "/tmp/elsewhere\n")


class Config(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.base)
        patcher = mock.patch.object(settings, "BASE", os.path.join(self.base, "rd-data"))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_no_config_yet(self):
        self.assertEqual(settings.load_config(), {})

    def test_write_json_round_trip(self):
        path = os.path.join(self.base, "new", "a.json")
        settings.write_json(path, {"a": 1, "b": "two"})
        with open(path) as f:
            self.assertEqual(json.load(f), {"a": 1, "b": "two"})

    def test_failed_write_keeps_old_file(self):
        path = os.path.join(self.base, "a.json")
        settings.write_json(path, {"old": True})
        with self.assertRaises(TypeError):
            settings.write_json(path, {"new": True, "cannot": object()})   # fails halfway through
        with open(path) as f:
            self.assertEqual(json.load(f), {"old": True})
        self.assertEqual(os.listdir(self.base), ["a.json"])

    def cli(self, *args):
        env = {k: v for k, v in os.environ.items() if not k.startswith("RD_")} | {"RD_BASE": settings.BASE}
        return subprocess.run([sys.executable, "-m", "common.settings", *args], env=env, capture_output=True, text=True)

    def test_get_missing(self):
        for config in (None, {"timezone": "UTC"}):
            if config:
                settings.write_json(settings.config_path(), config)
            done = self.cli("get", "clean_checkpoint")
            self.assertEqual((done.returncode, done.stdout), (0, "\n"), done.stderr)

    def test_set_then_get(self):
        self.assertEqual(self.cli("set", "timezone", "UTC").returncode, 0)     # makes the folder and file
        self.assertEqual(self.cli("set", "clean_checkpoint", "v2").returncode, 0)
        self.assertEqual(self.cli("get", "clean_checkpoint").stdout, "v2\n")
        self.assertEqual(settings.load_config(), {"timezone": "UTC", "clean_checkpoint": "v2"})

    def assert_refused(self, *args):
        self.cli("set", "timezone", "UTC")
        with open(settings.config_path(), "rb") as f:
            before = f.read()
        done = self.cli(*args)
        self.assertNotEqual(done.returncode, 0)
        self.assertTrue(done.stderr)
        with open(settings.config_path(), "rb") as f:
            self.assertEqual(f.read(), before)

    def test_unknown_key(self):
        self.assert_refused("set", "colour", "blue")

    def test_not_a_number(self):
        self.assert_refused("set", "usd_in", "abc")

    def test_price_is_stored_as_a_number(self):
        self.assertEqual(self.cli("set", "usd_in", "3").returncode, 0)
        self.assertEqual(settings.load_config(), {"usd_in": 3})
        self.assertIsInstance(settings.load_config()["usd_in"], float)


class Awake(unittest.TestCase):
    def setUp(self):
        self.dir = helpers.workdir(self)
        patcher = mock.patch.object(settings, "SPRITE_ENV", helpers.sprite_env(self.dir))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_held_then_released(self):
        with settings.Awake():
            self.assertEqual(helpers.calls(self.dir), [["keep-awake", "--for", "15m"]])
        self.assertEqual(helpers.calls(self.dir), [["keep-awake", "--for", "15m"], ["keep-awake", "--release"]])

    def test_released_when_the_job_raises(self):
        with self.assertRaises(ZeroDivisionError):
            with settings.Awake():
                1 / 0
        self.assertEqual(helpers.calls(self.dir)[-1], ["keep-awake", "--release"])

    def test_renewed_until_the_end(self):
        with mock.patch.object(settings, "AWAKE_RENEW_S", 0.1):
            with settings.Awake():
                time.sleep(0.5)
            time.sleep(0.3)
        held = [c for c in helpers.calls(self.dir) if c == ["keep-awake", "--for", "15m"]]
        self.assertGreaterEqual(len(held), 3)
        self.assertEqual(helpers.calls(self.dir)[-1], ["keep-awake", "--release"])     # nothing renewed after the end

    def test_keep_awake_fails(self):
        with open(os.path.join(self.dir, "exit"), "w") as f:
            f.write("1")
        ran, err = [], StringIO()
        with redirect_stderr(err):
            with settings.Awake():
                ran.append(True)
        self.assertEqual(ran, [True])
        self.assertIn("warning", err.getvalue())

    def test_keep_awake_missing(self):
        ran, err = [], StringIO()
        with mock.patch.object(settings, "SPRITE_ENV", [os.path.join(self.dir, "no-such-command")]):
            with redirect_stderr(err):
                with settings.Awake():
                    ran.append(True)
        self.assertEqual(ran, [True])
        self.assertEqual(err.getvalue().count("warning"), 2)
