"""Slice 5: the model explains a bad night in plain words; code decides the verdict. With the real anthropic package
(in .tools/lib) against a fake model in this process, found through the small Box's gateway list, so nothing
costs money."""
import contextlib
import copy
import html
import io
import json
import os
import subprocess
import sys
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from agent import ledger, night, web
from common import settings
from tests import helpers, test_walk_back, test_web

LIB = os.path.join(helpers.ROOT, ".tools", "lib")
ASK = "/anthropic"                      # where the fake connection leads; the package adds /v1/messages
LIMIT = "3"                             # the overall limit in these tests, in seconds
SLACK = 4                               # how much longer than the limit a call may take before the test says no
NOW = test_web.NOW
SECRET = helpers.SECRET_WORD
NOTE = "Written by an AI model. Code decided the verdict."
TWO = ("The file stops partway through your notes, so the database can't finish loading. "
       "The backup job didn't notice because it only checked that a file existed.")
NUMBERED = ("240 notes were expected and 0 came back, because the file stops at line 57. "
            "The backup is 3 hours old.")
ERROR = "pg_restore: error: could not read from input file: end of file\npg_restore: error: at line 57 of the data"
DETAIL = ("pg_restore: error: could not read from input file: end of file\n"
          f'CONTEXT:  COPY memo, line 57, column content: "{SECRET}"\n'
          f"1\t{SECRET}\tPRIVATE\n"
          "pg_restore: error: at line 57 of the data")
LABELS = ["The backup arrived", "It is the same file that was made", "The database restores", "Row counts match",
          "The app opens", "Photo files are there and undamaged", "Photos open in the app",
          "It looks like the last good backup"]
FACTS = {"verdict": "broken", "reason": "restore_failed",
         "checks": [{"label": label, "status": status} for label, status in
                    zip(LABELS, ["pass", "pass", "fail"] + ["not_checked"] * 5)],
         "notes_expected": 240, "notes_restored": 0, "error": ERROR, "backup_age_hours": 3}
ALLOWED = {"model", "max_tokens", "messages", "system", "output_config", "stream", "thinking", "metadata"}


def the_model():
    from agent import model            # here, so that the other tests in this file run before model.py exists
    return model


def need_the_package(test):
    """Fails, never skips, if the real package isn't where the tests look for it."""
    test.assertTrue(os.path.isdir(os.path.join(LIB, "anthropic-2.25.0.dist-info")),
                    f"the anthropic package 2.25.0 is not in {LIB}. Install it with the Python that tests/run.sh "
                    "uses: python3 -m pip install --target .tools/lib anthropic==2.25.0")


def configure(**change):
    """config.json with the test model's name and prices, merged into what is there."""
    config = {**settings.load_config(), "model": "test-model", "usd_in": 3.0, "usd_out": 15.0, **change}
    settings.write_json(settings.config_path(), {k: v for k, v in config.items() if v is not None})


def connect(box, fake):
    """Adds the model's connection to the small Box's gateway list, as Fly lists a connected one. Gives the entry."""
    entry = {"upstream_host": "api.anthropic.com", "gateway_base_url": fake.url + ASK}
    box.connections.append(entry)
    return entry


def bad_night(**change):
    """Tonight's backup does not restore and an older one does, as night.py saves it, with private things in
    every place the model must never see."""
    check = test_web.check
    tonight = {"backup_id": "2027-01-01T020003Z", "recipe_origin": "default",
               "data_dir": "/home/sprite/restored-5f0c9a1e",
               "wipe": {"new_instance": True, "marker_gone": True, "leftovers": 0, "seconds": 3.1,
                        "instance": "9f2c41d07a1b"},
               "isolation": {"internet": "blocked", "connections": 0},
               "checks": [check("arrived", "pass"), check("same_file", "pass"),
                          check("restores", "fail", detail=DETAIL, label=f"owner@example.com {SECRET}"),
                          check("counts", "not_checked", detail="not run"), check("app_opens", "not_checked"),
                          check("photo_files", "not_checked"), check("photos_open", "not_checked"),
                          check("looks_like_last_proven", "not_checked")],
               "timings": {"download_s": 0.5},
               "facts": {"expected": {"notes": 240, "photos": 20, "owner": SECRET}, "restored": {"notes": 0}},
               "usual_check": {"list_exit": 0}}
    older = {**test_web.record()["attempts"][0], "backup_id": "2026-12-31T020003Z"}
    run = test_web.record(verdict="broken", reason="restore_failed", attempts=[tonight, older], headline=SECRET,
                          findings=[SECRET], error="Traceback at 10.0.0.5", explanation=None,
                          walk_back={"result": "found", "backup_id": "2026-12-31T020003Z",
                                     "taken_at": "2026-12-31T02:00:03Z", "tried": 1},
                          last_proven={"backup_id": "2026-12-31T020003Z", "taken_at": "2026-12-31T02:00:03Z",
                                       "tried_tonight": True})
    run.update(change)
    return run


def no_backup_night(**change):
    return test_web.record(verdict="not_tested", reason="box_unavailable", attempts=[], backup_id=None,
                           recover_seconds=None, last_proven={"unreadable": True}, explanation=None, **change)


# The fake model: each answer is a function of (the request handler, the stop event).

def _events(text, stop, usage, thinking):
    events = [{"type": "message_start",
               "message": {"id": "msg_test", "type": "message", "role": "assistant", "model": "test-model",
                           "content": [], "stop_reason": None, "stop_sequence": None,
                           "usage": {"input_tokens": usage[0], "output_tokens": 1}}}]
    index = 0
    if thinking:                       # as the API streams a thinking summary; its number must not count
        events += [{"type": "content_block_start", "index": 0,
                    "content_block": {"type": "thinking", "thinking": "", "signature": ""}},
                   {"type": "content_block_delta", "index": 0,
                    "delta": {"type": "thinking_delta", "thinking": "Counting 999 things first."}},
                   {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "c2ln"}},
                   {"type": "content_block_stop", "index": 0}]
        index = 1
    if text is not None:               # in two parts, as a stream gives it
        half = len(text) // 2
        events += [{"type": "content_block_start", "index": index, "content_block": {"type": "text", "text": ""}},
                   {"type": "content_block_delta", "index": index, "delta": {"type": "text_delta", "text": text[:half]}},
                   {"type": "content_block_delta", "index": index, "delta": {"type": "text_delta", "text": text[half:]}},
                   {"type": "content_block_stop", "index": index}]
    delta = {"stop_reason": stop, "stop_sequence": None}
    if stop == "refusal":
        delta["stop_details"] = {"type": "refusal", "category": None, "explanation": None}
    events += [{"type": "message_delta", "delta": delta, "usage": {"output_tokens": usage[1]}},
               {"type": "message_stop"}]
    return events


def _sse(events):
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()


def _stream_headers(h):
    h.send_response(200)
    h.send_header("Content-Type", "text/event-stream")
    h.end_headers()


def say(text, stop="end_turn", usage=(1000, 500), thinking=True):
    """A whole streamed answer."""
    def answer(h, stopped):
        _stream_headers(h)
        h.wfile.write(_sse(_events(text, stop, usage, thinking)))
    return answer


def status(code, retry_after="0"):
    """An error answer, as the API gives it."""
    def answer(h, stopped):
        kind = {429: "rate_limit_error", 529: "overloaded_error"}.get(code, "api_error")
        body = json.dumps({"type": "error", "error": {"type": kind, "message": "a test error"}}).encode()
        h.send_response(code)
        h.send_header("Content-Type", "application/json")
        h.send_header("retry-after", retry_after)
        h.send_header("Content-Length", str(len(body)))
        h.end_headers()
        h.wfile.write(body)
    return answer


def hang(h, stopped):
    """Reads the request and never answers."""
    stopped.wait(60)


def drip(h, stopped):
    """Starts a stream, then sends a ping every 0.2 s for ever: no single read ever waits long."""
    _stream_headers(h)
    h.wfile.write(_sse(_events(None, "end_turn", (1000, 1), False)[:1]))
    while not stopped.wait(0.2):
        h.wfile.write(b'event: ping\ndata: {"type": "ping"}\n\n')


def garbage(h, stopped):
    _stream_headers(h)
    h.wfile.write(b"event: message_start\ndata: {this is not json\n\n")


class FakeModel:
    """A stand-in for the model behind Fly's connection, in this process. Every request gets the next of
    self.answers (the last one stays), and is kept in self.requests as {path, headers (lower-case names), raw,
    body}. on_request, if set, is called before the answer, in the server's thread."""

    def __init__(self, test):
        fake = self
        self.answers, self.requests, self.on_request = [say(TWO)], [], None
        self.stopped = threading.Event()

        class Handler(helpers.Quiet):
            def handle_one_request(self):
                try:
                    super().handle_one_request()
                except OSError:                # the caller gave up: that is what the limit is for
                    pass

            def do_POST(self):
                fake.answer(self)

            do_GET = do_PUT = do_POST

        self.url = f"http://127.0.0.1:{helpers.serve(test, Handler).server_port}"
        test.addCleanup(self.stopped.set)      # before the server closes: cleanups run last first

    def answer(self, h):
        raw = h.rfile.read(int(h.headers.get("Content-Length") or 0))
        try:
            body = json.loads(raw)
        except ValueError:
            body = None
        self.requests.append({"path": h.path, "headers": {k.lower(): v for k, v in h.headers.items()},
                              "raw": raw, "body": body})
        h.close_connection = True
        if self.on_request:
            self.on_request()
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        answer(h, self.stopped)


def user_text(body):
    """The text of the one user message."""
    content = body["messages"][0]["content"]
    return content if isinstance(content, str) else "".join(b["text"] for b in content if b.get("type") == "text")


def system_text(body):
    system = body.get("system") or ""
    return system if isinstance(system, str) else "".join(b["text"] for b in system if b.get("type") == "text")


def child_env(**values):
    """The environment for a fresh Python: no RD_ settings or package path from this one, then VALUES."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("RD_") and k != "PYTHONPATH"}
    return {**env, **values}


class ModelCase(unittest.TestCase):
    """explain() and its friends against the fake model."""

    def setUp(self):
        need_the_package(self)
        helpers.use(self, {"RD_BASE": helpers.workdir(self), "RD_MODEL_LIB": LIB, "RD_MODEL_TIMEOUT_S": LIMIT})
        self.box = helpers.SmallBox(self)
        self.fake = FakeModel(self)
        self.entry = connect(self.box, self.fake)
        configure()
        self.model = the_model()

    def explain(self, *answers, facts=FACTS):
        if answers:
            self.fake.answers = list(answers)
        began = time.monotonic()
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            result = self.model.explain(copy.deepcopy(facts))
        self.seconds = time.monotonic() - began
        return result

    def assert_unavailable(self, *answers, asked=True):
        self.assertIsNone(self.explain(*answers))
        self.assertLess(self.seconds, float(LIMIT) + SLACK)
        self.assertEqual(bool(self.fake.requests), asked, self.fake.requests)

    def child(self, code, lib=LIB):
        """CODE in a fresh Python without site-packages, as on the agent before the package is installed."""
        env = child_env(RD_BASE=settings.BASE, RD_GATEWAY_URL=settings.GATEWAY_URL, RD_MODEL_LIB=lib,
                        RD_MODEL_TIMEOUT_S=LIMIT)
        return subprocess.run([sys.executable, "-S", "-c", code], cwd=helpers.ROOT, env=env, capture_output=True,
                              text=True, timeout=60)


class InToolsLib(unittest.TestCase):
    def test_in_tools_lib(self):
        need_the_package(self)


class Package(ModelCase):
    def test_the_agent_runs_without_the_package(self):
        done = self.child("from agent import ledger, model, night, web; print('ok')", lib=helpers.workdir(self))
        self.assertEqual((done.returncode, done.stdout.strip()), (0, "ok"), done.stderr)

    def test_imported_only_when_needed(self):
        done = self.child("import sys; from agent import ledger, model, night, web; print('anthropic' in sys.modules)")
        self.assertEqual((done.returncode, done.stdout.strip()), (0, "False"), done.stderr)

    def test_no_package_in_a_fresh_process(self):
        code = ("import json, sys; from agent import model; "
                f"print(json.dumps(model.explain({FACTS!r})))")
        done = self.child(code, lib=helpers.workdir(self))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout.strip().splitlines()[-1], "null")
        self.assertEqual(self.fake.requests, [])


class Address(ModelCase):
    def test_the_connected_entry(self):
        self.assertEqual(self.model.address(), self.fake.url + ASK)

    def test_a_trailing_slash(self):
        self.entry["gateway_base_url"] += "/"
        self.assertEqual(self.model.address(), self.fake.url + ASK)

    def test_no_connection(self):
        self.box.connections.remove(self.entry)
        self.assertIsNone(self.model.address())

    def test_only_connected_counts(self):
        self.box.connections.remove(self.entry)       # listed as one nobody has connected: never used
        listed = {"connections": self.box.connections, "restricted": [self.entry], "available": [self.entry]}
        self.box.script = [{"match": "/v1/gateway/list", "body": json.dumps(listed).encode()}]
        self.assertIsNone(self.model.address())

    def test_gateway_down(self):
        helpers.use(self, {"RD_GATEWAY_URL": f"http://127.0.0.1:{helpers.free_port()}/v1/gateway/list"})
        self.assertIsNone(self.model.address())

    def test_gateway_unreadable(self):
        for body in (b"{", b"[]", b'{"connections": 5}', b'{"connections": [5]}', b'{"other": []}'):
            with self.subTest(body):
                self.box.script = [{"match": "/v1/gateway/list", "body": body}]
                self.assertIsNone(self.model.address())


class Answer(ModelCase):
    def test_normal(self):
        result = self.explain()
        self.assertEqual(set(result), {"text", "usd"})
        self.assertEqual(result["text"], TWO)
        self.assertAlmostEqual(result["usd"], 1000 * 3 / 1e6 + 500 * 15 / 1e6)     # 0.0105
        self.assertEqual(len(self.fake.requests), 1)

    def test_cost(self):
        result = self.explain(say(TWO, usage=(2_000_000, 100_000)))
        self.assertAlmostEqual(result["usd"], 7.5)
        configure(usd_in=1.0, usd_out=5.0)
        self.assertAlmostEqual(self.explain(say(TWO))["usd"], 1000 * 1 / 1e6 + 500 * 5 / 1e6)

    def test_no_prices(self):
        configure(usd_in=None, usd_out=None)
        result = self.explain()
        self.assertEqual(result["text"], TWO)
        self.assertIsNone(result["usd"])                    # unknown, never a made-up 0

    def test_thinking_is_not_the_text(self):
        self.assertEqual(self.explain(say(TWO, thinking=True))["text"], TWO)     # its 999 is not checked either
        self.assertEqual(self.explain(say(NUMBERED, thinking=False))["text"], NUMBERED)


class Request(ModelCase):
    def asked(self):
        self.assertIsNotNone(self.explain(), self.fake.requests)
        [request] = self.fake.requests
        return request

    def test_path_and_placeholder_key(self):
        request = self.asked()
        self.assertEqual(request["path"], ASK + "/v1/messages")          # no second /v1
        self.assertEqual(request["headers"].get("authorization"), "Bearer sprites")   # how 2.25.0 sends a key
        self.assertNotIn("x-api-key", request["headers"])              # the placeholder is the only key sent

    def test_the_environment_changes_nothing(self):
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "sk-not-this-one",
                                          "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{helpers.free_port()}"}):
            request = self.asked()
        self.assertEqual((request["path"], request["headers"].get("authorization")),
                         (ASK + "/v1/messages", "Bearer sprites"))

    def test_settings(self):
        body = self.asked()["body"]
        self.assertEqual((body["max_tokens"], body["output_config"], body.get("stream")), (4000, {"effort": "low"}, True))

    def test_nothing_the_api_refuses(self):
        body = self.asked()["body"]
        self.assertLessEqual(set(body), ALLOWED)
        for name in ("temperature", "top_p", "top_k", "tool_choice", "tools"):
            self.assertNotIn(name, body)
        self.assertIn(body.get("thinking", {"type": "adaptive"}).get("type"), ("adaptive",))   # never switched off
        self.assertNotIn("budget_tokens", json.dumps(body.get("thinking")))
        self.assertEqual([m["role"] for m in body["messages"]], ["user"])     # no answer started for the model

    def test_model_name_from_config(self):
        self.assertEqual(self.asked()["body"]["model"], "test-model")
        self.fake.requests.clear()
        configure(model="another-test-model")
        self.assertEqual(self.asked()["body"]["model"], "another-test-model")

    def test_the_facts_are_data(self):
        body = self.asked()["body"]
        self.assertEqual(json.loads(user_text(body)), FACTS)                 # the facts, and nothing else
        self.assertTrue(system_text(body).strip())                           # the instructions are apart
        for line in ERROR.splitlines():
            self.assertNotIn(line, system_text(body))


class Limit(ModelCase):
    def test_hangs(self):
        self.assert_unavailable(hang)

    def test_drips(self):
        self.assert_unavailable(drip)

    def test_429_with_a_long_wait(self):
        self.assert_unavailable(status(429, retry_after="30"))           # the package would wait; the limit doesn't

    def test_connection_refused(self):
        self.entry["gateway_base_url"] = f"http://127.0.0.1:{helpers.free_port()}{ASK}"
        self.assertIsNone(self.explain())
        self.assertLess(self.seconds, float(LIMIT) + SLACK)


class Errors(ModelCase):
    def test_429(self):
        self.assert_unavailable(status(429))

    def test_5xx(self):
        for code in (500, 502, 529):
            with self.subTest(code):
                self.assert_unavailable(status(code))

    def test_429_once_then_an_answer(self):
        result = self.explain(status(429), say(TWO))                     # the package tries again by itself
        self.assertEqual(result["text"], TWO)
        self.assertEqual(len(self.fake.requests), 2)

    def test_garbage(self):
        self.assert_unavailable(garbage)

    def test_odd_facts(self):
        self.assertIsNone(self.explain(facts={"verdict": "broken", "odd": {1, 2}}))     # can't be sent: no raise


class Refused(ModelCase):
    def test_refusal(self):
        self.assert_unavailable(say(TWO, stop="refusal"))

    def test_max_tokens(self):
        self.assert_unavailable(say(TWO, stop="max_tokens"))

    def test_other_stop_reasons(self):
        for stop in ("pause_turn", "tool_use", "stop_sequence"):
            with self.subTest(stop):
                self.assert_unavailable(say(TWO, stop=stop))

    def test_over_60_words(self):
        sixty = " ".join(["word"] * 59) + " end."
        self.assertEqual(self.explain(say(sixty))["text"], sixty)
        self.assert_unavailable(say(sixty + " more"))

    def test_invented_number(self):
        self.assertEqual(self.explain(say(NUMBERED))["text"], NUMBERED)   # 240, 0, 57 and 3 are in the facts
        for text in (TWO + " It lost 250 notes.", TWO + " About 12.5 percent.", TWO + " Since 2027."):
            with self.subTest(text):
                self.assert_unavailable(say(text))

    def test_a_number_is_a_whole_number(self):
        for text in (TWO + " It kept 24 notes.", TWO + " It kept 40 notes.", TWO + " It kept 2.40 notes.",
                     TWO + " It kept 5 notes."):                          # parts of 240 and 57, not numbers in them
            with self.subTest(text):
                self.assert_unavailable(say(text))
        thousands = {**FACTS, "notes_expected": 1240}
        self.fake.answers = [say("1,240 notes were expected and 0 came back.")]
        self.assertEqual(self.explain(facts=thousands)["text"], "1,240 notes were expected and 0 came back.")

    def test_technical_names(self):
        for text in (" See /home/sprite/x.", " See C:\\dump.", " Mail owner@example.com.", " The restored_db failed.",
                     " It failed at 10.0.0.5.", " It failed at fdaa::3.", " I am test-model.", " Test thinks so.",
                     " TEST-MODEL says so."):
            with self.subTest(text):
                self.assert_unavailable(say(TWO + text))
        self.assertEqual(self.explain(say(TWO + " The tester saw it."))["text"], TWO + " The tester saw it.")

    def test_numbers_in_words(self):
        for word in ("two", "Twelve", "fifteen", "TWENTY", "twenty-five", "ninety", "hundred", "thousand", "million",
                     "dozen", "half", "quarter"):
            with self.subTest(word):
                self.assert_unavailable(say(TWO + f" About {word} notes."))
        for word in ("one", "first", "second", "often", "tension"):                   # whole words only
            with self.subTest(word):
                self.assertEqual(self.explain(say(TWO + f" The {word} case."))["text"], TWO + f" The {word} case.")

    def test_broken_characters(self):
        self.assert_unavailable(say(TWO + " \ud83d"))                  # half an emoji: it can't be encoded

    def test_empty(self):
        for text in ("", "   \n  "):
            with self.subTest(text):
                self.assert_unavailable(say(text))

    def test_no_text(self):
        self.assert_unavailable(say(None))


class Nothing(ModelCase):
    def test_no_connection(self):
        self.box.connections.remove(self.entry)
        self.assert_unavailable(asked=False)

    def test_no_model_name(self):
        for change in ({"model": ""}, {"model": None}):
            with self.subTest(change):
                configure(**change)
                self.assert_unavailable(asked=False)

    def test_no_package(self):
        with mock.patch.dict(sys.modules, {"anthropic": None}):           # an import of it fails
            self.assert_unavailable(asked=False)


class Hello(ModelCase):
    def hello(self):
        env = child_env(RD_BASE=settings.BASE, RD_GATEWAY_URL=settings.GATEWAY_URL, RD_MODEL_LIB=LIB,
                        RD_MODEL_TIMEOUT_S=LIMIT)
        return subprocess.run([sys.executable, "-m", "agent.model", "hello"], cwd=helpers.ROOT, env=env,
                              capture_output=True, text=True, timeout=60)

    def test_reply_and_cost(self):
        self.fake.answers = [say("Hello from the test.")]
        done = self.hello()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("Hello from the test.", done.stdout)
        self.assertIn("0.0105", done.stdout)                               # dollars, from usage and the prices
        [request] = self.fake.requests
        self.assertLessEqual(set(request["body"]), ALLOWED)
        self.assertNotIn("temperature", request["body"])

    def test_no_connection(self):
        self.box.connections.remove(self.entry)
        self.assertNotEqual(self.hello().returncode, 0)


class Facts(unittest.TestCase):
    def setUp(self):
        self.model = the_model()

    def test_a_broken_night(self):
        self.assertEqual(self.model.facts(bad_night()), FACTS)

    def test_a_night_without_a_backup(self):
        self.assertEqual(self.model.facts(no_backup_night()),
                         {"verdict": "not_tested", "reason": "box_unavailable", "checks": [], "notes_expected": None,
                          "notes_restored": None, "error": "", "backup_age_hours": None})

    def test_nothing_private(self):
        text = json.dumps(self.model.facts(bad_night()))
        for private in (SECRET, "owner", "PRIVATE", "restored-5f0c9a1e", "9f2c41d07a1b", "Traceback", "10.0.0.5",
                        "2027-01-01T050002Z", "2027-01-01T020003Z", "2026-12-31T020003Z", "label for"):
            self.assertNotIn(private, text)

    def test_no_paths_addresses_or_names(self):
        run = bad_night()
        run["attempts"][0]["checks"][2]["detail"] = (
            'pg_restore: error: could not open file "/home/sprite/restored-5f0c9a1e/base/1": No such file\n'
            "pg_restore: error: connection to server at 10.0.0.5, port 5432 failed\n"
            "pg_restore: error: connection to server at fdaa:0:1a2b::3 failed\n"
            'pg_restore: error: database "restored_5f0c9a1e" does not exist')
        self.assertEqual(self.model.facts(run)["error"],
                         'pg_restore: error: could not open file "a file": No such file\n'
                         "pg_restore: error: connection to server at an address, port 5432 failed\n"
                         "pg_restore: error: connection to server at an address failed\n"
                         'pg_restore: error: database "the restored copy" does not exist')

    def test_the_instructions(self):
        for verdict in ("broken", "looks_wrong", "no_backup", "not_tested"):     # what each one means
            self.assertIn(verdict, self.model.SYSTEM)
        for said in ("lost for good", "can't be recovered", "no other backup", "digits", "paths"):
            self.assertIn(said, self.model.SYSTEM)

    def test_the_last_20_lines(self):
        lines = [f"pg_restore: error: problem {n}" for n in range(1, 26)]
        run = bad_night()
        run["attempts"][0]["checks"][2]["detail"] = "\n".join(lines)
        self.assertEqual(self.model.facts(run)["error"], "\n".join(lines[5:]))

    def test_odd_records(self):
        keys = set(FACTS)
        odd_checks = [None, 5, {"id": "restores", "status": "fail", "detail": 5}, {"id": "nope", "status": "fail"}]
        for run in ({}, {"attempts": "x"}, {"attempts": [None]}, bad_night(verdict="<b>", reason=5),
                    bad_night(backup_id="x"), bad_night(finished_at=None), bad_night(finished_at="2027-13-45T99:00:00Z"),
                    bad_night(attempts=[{**bad_night()["attempts"][0], "checks": odd_checks}]),
                    bad_night(attempts=[{**bad_night()["attempts"][0], "facts": "x", "checks": "x"}])):
            with self.subTest(run):
                facts = self.model.facts(run)
                self.assertEqual(set(facts), keys)
                json.dumps(facts, allow_nan=False)
                self.assertNotIn("<b>", json.dumps(facts))


DRILLED = ("verdict", "reason", "backup_id", "attempts", "last_proven", "walk_back", "findings", "recover_seconds")
OLDER = {"backup_id": "2026-12-31T020003Z", "taken_at": "2026-12-31T02:00:03Z", "dump": {"sha256": "a" * 64},
         "files": {"sha256": "b" * 64}, "tables": {"memo": {"rows": 240, "columns": {}}}, "facts": {"notes": 240},
         "recipe": helpers.DEFAULT_RECIPE}                            # as drill gives it


class Told(unittest.TestCase):
    """_night with a stand-in drill that leaves a fixed outcome, the small Box and the fake model."""

    def setUp(self):
        need_the_package(self)
        helpers.use(self, {"RD_BASE": helpers.workdir(self), "RD_MODEL_LIB": LIB, "RD_MODEL_TIMEOUT_S": LIMIT})
        self.box = helpers.SmallBox(self)
        self.fake = FakeModel(self)
        self.entry = connect(self.box, self.fake)
        patcher = mock.patch.object(settings, "SPRITE_ENV", helpers.sprite_env(helpers.workdir(self)))
        patcher.start()
        self.addCleanup(patcher.stop)
        configure()
        self.outcome, self.passed = bad_night(), None

    def drill(self, run, pretend=None):
        run.update(copy.deepcopy({k: v for k, v in self.outcome.items() if k in DRILLED}))
        return copy.deepcopy(self.passed), []

    def night(self, *argv, kind="manual"):
        """One drill with the stand-in: (exit code, its record)."""
        with mock.patch.object(settings, "now", return_value=NOW), mock.patch.object(night, "drill", self.drill), \
                redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
            code = night.main(["--kind", kind, *argv])
        self.lines = out.getvalue().splitlines()
        return code, ledger.latest(ledger.KINDS)

    def report(self, run):
        [data] = [f["data"].decode() for f in self.box.files.values() if f["name"] == run["run_id"] + ".md"]
        return data

    def test_saved_before_the_model_is_asked(self):
        seen = []
        self.fake.on_request = lambda: seen.append((ledger.latest(ledger.KINDS), self.box.folder_named(
            "restore-drill", "reports")))
        self.fake.answers = [hang]                                     # and it never answers
        code, run = self.night()
        self.assertTrue(seen, self.lines)
        saved, reports = seen[0]
        self.assertEqual((saved["state"], saved["verdict"], saved["reason"]), ("done", "broken", "restore_failed"))
        self.assertEqual(saved["headline"], run["headline"])
        self.assertIsNone(saved.get("explanation"))
        self.assertIsNone(reports)                                     # no report yet: it would hold no explanation
        self.assertEqual((code, run["explanation"], run["report_saved"]), (0, {"text": None}, True))

    def test_last_good_before_the_model(self):
        self.passed = OLDER                                            # the walk back found an older one
        seen = []
        self.fake.on_request = lambda: seen.append(self.box.folder_named("restore-drill", "last-good"))
        code, run = self.night()
        self.assertTrue(seen, self.lines)
        self.assertIsNotNone(seen[0], self.lines)                    # Restore never waits for the model
        self.assertEqual(run["last_proven"]["backup_id"], OLDER["backup_id"])
        self.assertEqual(run["explanation"]["text"], TWO)

    def test_explanation_saved_before_the_report(self):
        real, seen = ledger.save_report, []

        def save_report(run):
            seen.append((ledger.latest(ledger.KINDS), len(self.fake.requests)))
            return real(run)
        with mock.patch.object(ledger, "save_report", save_report):
            code, run = self.night()
        [(saved, asked)] = seen
        self.assertEqual(asked, 1)
        self.assertEqual(saved["explanation"]["text"], TWO)
        self.assertAlmostEqual(saved["explanation"]["usd"], 0.0105)
        self.assertEqual(run["explanation"], saved["explanation"])
        self.assertIn(TWO, self.report(run))
        self.assertIn(NOTE, self.report(run))

    def test_the_same_record_in_every_model_case(self):
        cases = [("normal", lambda stack: None),
                 ("hangs", lambda stack: self.fake.answers.__setitem__(0, hang)),
                 ("drips", lambda stack: self.fake.answers.__setitem__(0, drip)),
                 ("429", lambda stack: self.fake.answers.__setitem__(0, status(429))),
                 ("500", lambda stack: self.fake.answers.__setitem__(0, status(500))),
                 ("refusal", lambda stack: self.fake.answers.__setitem__(0, say(TWO, stop="refusal"))),
                 ("max_tokens", lambda stack: self.fake.answers.__setitem__(0, say(TWO, stop="max_tokens"))),
                 ("too long", lambda stack: self.fake.answers.__setitem__(0, say(" ".join(["word"] * 61)))),
                 ("invented number", lambda stack: self.fake.answers.__setitem__(0, say(TWO + " It lost 250 notes."))),
                 ("empty", lambda stack: self.fake.answers.__setitem__(0, say(""))),
                 ("no connection", lambda stack: self.box.connections.remove(self.entry)),
                 ("no package", lambda stack: stack.enter_context(mock.patch.dict(sys.modules, {"anthropic": None}))),
                 ("no model name", lambda stack: configure(model=""))]
        results = {}
        for name, change in cases:
            with self.subTest(name), contextlib.ExitStack() as stack:
                self.fake.answers = [say(TWO)]
                configure()
                if self.entry not in self.box.connections:
                    self.box.connections.append(self.entry)
                change(stack)
                began = time.monotonic()
                results[name] = self.night()
                self.assertLess(time.monotonic() - began, float(LIMIT) + SLACK + 5, name)
        code, normal = results["normal"]
        self.assertEqual(normal["explanation"]["text"], TWO)
        same = lambda run: {k: v for k, v in run.items() if k not in ("run_id", "explanation")}
        page = lambda run: {k: v for k, v in web.public_view(run, NOW).items() if k != "explanation"}
        for name, (other_code, run) in results.items():
            with self.subTest(name):
                self.assertEqual(other_code, code)
                self.assertEqual(same(run), same(normal))               # verdict, reason, headline, report, all
                self.assertEqual(page(run), page(normal))
                self.assertEqual((run["state"], run["verdict"], run["reason"], run["report_saved"]),
                                 ("done", "broken", "restore_failed", True))
                if name != "normal":
                    self.assertEqual(run["explanation"], {"text": None})
                    self.assertEqual(web.public_view(run, NOW)["explanation"], {"text": None})
                    self.assertIn("Explanation unavailable", self.report(run))

    def test_every_verdict_but_recoverable_asks(self):
        for outcome in (bad_night(), bad_night(verdict="looks_wrong", reason="looks_wrong"),
                        bad_night(verdict="no_backup", reason="none_arrived", backup_id=None),
                        no_backup_night()):
            with self.subTest(outcome["verdict"]):
                self.outcome, asked = outcome, len(self.fake.requests)
                code, run = self.night()
                self.assertEqual(len(self.fake.requests), asked + 1)
                self.assertEqual(run["explanation"]["text"], TWO)
                self.assertEqual(json.loads(user_text(self.fake.requests[-1]["body"]))["verdict"], outcome["verdict"])

    def test_a_good_night_asks_nothing(self):
        self.outcome = test_web.record()
        code, run = self.night()
        self.assertEqual((code, run["verdict"]), (0, "recoverable"))
        self.assertEqual(self.fake.requests, [])
        self.assertIsNone(run.get("explanation"))
        self.assertIsNone(web.public_view(run, NOW)["explanation"])
        self.assertNotIn("Explanation", self.report(run))

    def test_pretend_asks_nothing(self):
        self.outcome = no_backup_night()
        code, run = self.night("--pretend", "box_down", kind="rehearsal")
        self.assertEqual((run["verdict"], run["planted"]), ("not_tested", "box_down"))
        self.assertEqual(self.fake.requests, [])
        self.assertIsNone(run.get("explanation"))

    def test_nothing_private_is_sent(self):
        code, run = self.night()
        [request] = self.fake.requests
        self.assertEqual(json.loads(user_text(request["body"])), FACTS)
        sent = request["raw"] + json.dumps(request["headers"]).encode() + request["path"].encode()
        for private in (SECRET, "owner@example.com", "restored-5f0c9a1e", "9f2c41d07a1b", "10.0.0.5",
                        run["run_id"], "2027-01-01T020003Z", "2026-12-31T020003Z"):
            self.assertNotIn(private.encode(), sent)


class Shown(unittest.TestCase):
    def view(self, run):
        view = web.public_view(run, NOW)
        self.assertLessEqual(set(view), test_web.FIELDS)
        return view["explanation"]

    def test_the_explanation(self):
        self.assertEqual(self.view(bad_night(explanation={"text": TWO, "usd": 0.0105, "model": "test-model"})),
                         {"text": TWO})                                  # never the cost or the model's name
        self.assertEqual(self.view(bad_night(explanation={"text": NUMBERED})), {"text": NUMBERED})

    def test_unavailable(self):
        self.assertEqual(self.view(bad_night(explanation={"text": None})), {"text": None})

    def test_checked_again(self):
        for text in (" ".join(["word"] * 61), TWO + " It lost 250 notes.", "", 5, ["x"], {"a": 1}):
            with self.subTest(text):
                self.assertEqual(self.view(bad_night(explanation={"text": text, "usd": 0.01})), {"text": None})
        for odd in ("x", 5, [], {}, {"usd": 1}):
            with self.subTest(odd):
                self.assertEqual(self.view(bad_night(explanation=odd)), {"text": None})

    def test_odd_config(self):
        helpers.use(self, {"RD_BASE": helpers.workdir(self)})
        for config, shown in (("{", None), ("[]", None), ('{"model": 5}', TWO), ('{"model": "test-model"}', TWO)):
            with self.subTest(config):
                with open(settings.config_path(), "w") as f:
                    f.write(config)
                self.assertEqual(self.view(bad_night(explanation={"text": TWO})), {"text": shown})

    def test_a_good_night_shows_nothing(self):
        self.assertIsNone(self.view(test_web.record(explanation={"text": TWO})))
        self.assertIsNone(self.view(test_web.record()))
        self.assertIsNone(self.view(bad_night(explanation=None)))        # a run from before slice 5, or rehearsed

    def test_odd_records(self):
        for change in ({"attempts": "x"}, {"verdict": "great"}, {"finished_at": None}):
            with self.subTest(change):
                json.dumps(web.public_view(bad_night(explanation={"text": TWO}, **change), NOW), allow_nan=False)


class ShownPage(unittest.TestCase):
    def setUp(self):
        helpers.use(self, {"RD_BASE": helpers.workdir(self)})
        configure()
        self.url = f"http://127.0.0.1:{helpers.serve(self, web.handler('public')).server_port}"

    def get(self, path):
        with mock.patch.object(settings, "now", return_value=NOW):
            return helpers.get(self.url + path)[1].decode()

    def shown(self, run):
        """The page as it is before any script runs."""
        ledger.save(run)
        return self.get("/").split("<script>")[0]

    def test_without_javascript(self):
        page = self.shown(bad_night(explanation={"text": TWO}))
        self.assertRegex(page, r'<div id="explanation">')
        self.assertIn(f'<p id="explanation-text">{html.escape(TWO)}</p>', page)
        self.assertIn(f'<p class="small" id="explanation-note">{NOTE}</p>', page)

    def test_unavailable(self):
        page = self.shown(bad_night(explanation={"text": None}))
        self.assertRegex(page, r'<div id="explanation">')
        self.assertRegex(page, r'<p id="explanation-text">Explanation unavailable\.?</p>')
        self.assertRegex(page, r'<p class="small" id="explanation-note" hidden>')

    def test_hidden(self):
        self.assertRegex(self.get("/").split("<script>")[0], r'<div id="explanation" hidden>')      # no runs
        self.assertRegex(self.shown(test_web.record()), r'<div id="explanation" hidden>')
        self.assertRegex(self.shown(bad_night(explanation=None)), r'<div id="explanation" hidden>')

    def test_escaped(self):
        text = 'The file stops <b>partway & the job didn\'t "notice".'
        page = self.shown(bad_night(explanation={"text": text}))
        self.assertIn(html.escape(text), page)
        self.assertNotIn("<b>partway", self.get("/"))

    def test_the_owner_page_shows_it_only_as_text(self):
        owner = f"http://127.0.0.1:{helpers.serve(self, web.handler('owner')).server_port}"
        for text in ("The <b>file stops partway.",
                     "See {{token}} and {{headline}} in {{owner}}."):       # the model's text fills no placeholder
            with self.subTest(text):
                public = self.shown(bad_night(explanation={"text": text}))
                page = helpers.get(owner + "/")[1].decode()
                for shown in (public, page):
                    self.assertIn(f'<p id="explanation-text">{html.escape(text)}</p>', shown)
                self.assertEqual((page.count(web.TOKEN), public.count(web.TOKEN)), (1, 0))

    def test_broken_characters(self):
        ledger.save(bad_night(explanation={"text": TWO + " \ud83d"}))
        with mock.patch.object(settings, "now", return_value=NOW):
            for path in ("/", "/api/state"):
                self.assertEqual(helpers.get(self.url + path)[0], 200, path)
        self.assertEqual(json.loads(self.get("/api/state"))["explanation"], {"text": None})

    def test_the_script_writes_no_html(self):
        page = self.get("/")
        for writes_html in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write"):
            self.assertNotIn(writes_html, page)
        self.assertIn("explanation", page.split("<script>")[1])          # the script shows it too

    def test_the_model_is_never_named(self):
        ledger.save(bad_night(explanation={"text": TWO, "usd": 0.0105, "model": "test-model"}))
        for path in ("/", "/api/state"):
            self.assertNotIn("test-model", self.get(path), path)

    def test_in_the_state(self):
        ledger.save(bad_night(explanation={"text": TWO, "usd": 0.0105}))
        self.assertEqual(json.loads(self.get("/api/state"))["explanation"], {"text": TWO})


class Reported(unittest.TestCase):
    def test_the_explanation(self):
        text = ledger.markdown(bad_night(explanation={"text": TWO, "usd": 0.0105, "model": "test-model"}))
        self.assertIn("## Explanation", text)
        self.assertIn(TWO, text)
        self.assertIn(NOTE, text)
        for private in ("test-model", "0.0105", SECRET):
            self.assertNotIn(private, text)

    def test_unavailable(self):
        text = ledger.markdown(bad_night(explanation={"text": None}))
        self.assertIn("Explanation unavailable", text)
        self.assertNotIn(NOTE, text)

    def test_a_good_night(self):
        self.assertNotIn("Explanation", ledger.markdown(test_web.record()))
        self.assertNotIn("Explanation", ledger.markdown(test_web.record(explanation={"text": TWO})))

    def test_broken_characters(self):
        text = ledger.markdown(bad_night(explanation={"text": TWO + " \ud83d"}))
        text.encode()
        self.assertIn("Explanation unavailable", text)

    def test_checked_again(self):
        text = ledger.markdown(bad_night(explanation={"text": TWO + " It lost 250 notes."}))
        self.assertIn("Explanation unavailable", text)
        self.assertNotIn("250", text)


class CheckModelName(test_web.Ops):
    """ops/deploy.sh check also looks for the model's name, from MODEL in ops/local.env, and never prints it."""

    def ops(self, script, *args, now=None):
        code = super().ops(script, *args, now=now)
        self.assertNotIn("test-model-x", self.output.lower())
        return code

    def test_the_model_name_is_searched_for(self):
        for word in ("test-model-x", "TEST-MODEL-X", "Written by Test-Model-X."):
            with self.subTest(word):
                self.page(f"<html>Broken. {word}</html>".encode())
                self.assertEqual(self.ops("deploy.sh", "check"), 1)
                self.assertIn("FAILED", self.output)

    def test_the_real_page_passes(self):
        url = f"http://127.0.0.1:{helpers.serve(self, web.handler('public')).server_port}"
        helpers.use(self, {"RD_BASE": helpers.workdir(self)})
        configure(model="test-model-x")
        ledger.save(bad_night(explanation={"text": TWO, "usd": 0.0105, "model": "test-model-x"}))
        self.tell("url", url)
        self.assertEqual(self.ops("deploy.sh", "check"), 0, self.output)

    def test_no_model_name(self):
        self.env_file(MODEL="")                          # nothing to look for: an empty word would match every page
        self.assertEqual(self.ops("deploy.sh", "check"), 0, self.output)


class WholeStory(test_walk_back.Nights):
    """A cut-off backup on the real bench, explained; then the same night with the connection gone."""

    def setUp(self):
        need_the_package(self)
        super().setUp()
        helpers.use(self, {"RD_MODEL_LIB": LIB, "RD_MODEL_TIMEOUT_S": LIMIT})
        self.fake = FakeModel(self)
        self.entry = connect(self.box, self.fake)
        configure()

    def reports(self):
        return {f["name"]: f["data"].decode() for f in self.box.files.values() if f["name"].endswith(".md")}

    def test_broken_explained_then_without_the_model(self):
        self.add(1)
        self.add(0, cut=True)
        first = self.drilled()
        self.box.connections.remove(self.entry)          # as if model-ok were taken off the agent
        second = self.drilled()
        for run in (first, second):
            self.assert_verdict(run, "broken", "restore_failed")
        self.assertEqual((first["headline"], first["walk_back"]), (second["headline"], second["walk_back"]))
        self.assertEqual(first["explanation"]["text"], TWO, self.lines)
        self.assertEqual(second["explanation"], {"text": None})
        [asked] = self.fake.requests
        sent = json.loads(user_text(asked["body"]))
        self.assertEqual((sent["verdict"], sent["reason"]), ("broken", "restore_failed"))
        self.assertEqual(sent["notes_restored"], web.public_view(first, self.now)["notes_restored"])
        self.assertNotIn(SECRET.encode(), asked["raw"])
        self.assertEqual(web.public_view(first, self.now)["explanation"], {"text": TWO})
        self.assertEqual(web.public_view(second, self.now)["explanation"], {"text": None})
        reports = self.reports()
        self.assertIn(TWO, reports[first["run_id"] + ".md"])
        self.assertIn("Explanation unavailable", reports[second["run_id"] + ".md"])
