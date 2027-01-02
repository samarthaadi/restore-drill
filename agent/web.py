"""Both pages: python3 -m agent.web public 8080, which only reads and changes nothing, and
python3 -m agent.web owner 8081, behind Fly's sign-in, which also has the Restore and drill buttons."""
import argparse
import hmac
import html
import http.client
import json
import math
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from agent import ledger, model, verdict
from common import box, recipe, settings

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PAGE = os.path.join(ROOT, "web", "page.html")
PREVIEW = os.path.join(ROOT, "web", "preview.png")        # the picture for link previews (slice 11)
HEADLINE_KINDS = ("nightly", "second_chance", "manual")      # wipe checks and rehearsals are never the headline
# The page's words for each check, fixed here: a label from a record never reaches the page.
LABELS = {"arrived": "The backup arrived", "same_file": "It is the same file that was made",
          "restores": "The database restores", "counts": "Row counts match", "app_opens": "The app opens",
          "photo_files": "Photo files are there and undamaged", "photos_open": "Photos open in the app",
          "looks_like_last_proven": "It looks like the last good backup"}
STATUSES = ("pass", "fail", "not_checked", "error")
STAGES = (("download", "download_s"), ("wipe", None), ("restore", "restore_db_s"), ("photos", "unpack_files_s"),
          ("checks", "checks_s"))
TIME = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")


def _time(value):
    try:
        return value if isinstance(value, str) and TIME.match(value) and settings.unstamp(value.replace(":", "")) else None
    except ValueError:                         # the right shape, but no such day or hour
        return None


def _number(value):
    try:
        return value if type(value) in (int, float) and math.isfinite(value) and value >= 0 else None
    except OverflowError:                      # an int too big for a float
        return None


def _count(value):
    return value if type(value) is int and value >= 0 else None


def _dict(value):
    return value if isinstance(value, dict) else {}


def _labelled(checks):
    """CHECKS as they may be shown: each with its fixed label and a known status."""
    return [{"label": LABELS[c["id"]], "status": c.get("status") if c.get("status") in STATUSES else "error"}
            for c in checks]


def public_view(run, now):
    """The only fields the page may show (section 5), each checked or made from fixed words. The loss is
    worked out for NOW, because it grows."""
    if run is None:
        return {"headline": "Nothing has been tested yet."}
    try:
        return _view(run, now)
    except (AttributeError, TypeError, ValueError, KeyError):     # an odd record must not take the page down
        return {"headline": "The last result could not be read."}


def _view(run, now):
    attempt = verdict.tonight(run)           # an older backup's passes are never shown as tonight's
    proven_at = _time(_dict(run.get("last_proven")).get("taken_at"))
    checks = [c for c in attempt.get("checks") or [] if isinstance(c, dict) and c.get("id") in LABELS]
    timings, wipe = _dict(attempt.get("timings")), _dict(attempt.get("wipe"))
    stages = [{"name": name, "seconds": _number(wipe.get("seconds") if key is None else timings.get(key))}
              for name, key in STAGES]
    facts = _dict(attempt.get("facts"))
    expected, restored = _dict(facts.get("expected")), _dict(facts.get("restored"))
    looked = _dict(attempt.get("usual_check")).get("list_exit")
    usual = [] if type(looked) is not int else [{"label": "The backup job said", "says": "finished"},
                                                 {"label": "File in Box", "says": "yes"},
                                                 {"label": "Quick look (pg_restore --list)",
                                                  "says": "fine" if looked == 0 else "failed"}]
    findings = run.get("findings") if isinstance(run.get("findings"), list) else []
    app_expected, app_shown = _app_notes(checks)
    return {"headline": verdict.headline(run),
            "verdict": run.get("verdict") if run.get("verdict") in verdict.FIRST_WORDS else None,
            "reason": run.get("reason") if run.get("reason") in verdict.WORDS else None,
            "kind": run.get("kind") if run.get("kind") in ledger.KINDS else None,
            "started_at": _time(run.get("started_at")), "finished_at": _time(run.get("finished_at")),
            "planted": bool(run.get("planted")),                  # a badge, never the record's own words
            "recover_seconds": _number(run.get("recover_seconds")),
            "last_proven_at": proven_at,
            "loss_text": verdict.loss_text(proven_at, now) if proven_at else
            "No backup has been proven yet." if run.get("last_proven") is None else
            "The last good backup is gone from Box or damaged there." if run.get("last_proven") == {"unusable": True}
            else verdict.WORDS["last_proven_unreadable"],
            "checks": _labelled(checks),
            "usual_checks": usual, "findings": [f for f in findings if verdict.finding(f)],
            "stages": [s for s in stages if s["seconds"] is not None],
            "notes_expected": _count(expected.get("notes")), "notes_restored": _count(restored.get("notes")),
            "photos_expected": _photo_count(checks, "expected", _count(expected.get("photos"))), "photos_opened": None,
            "photos_found": _photo_count(checks, "actual", None),
            "app_notes_expected": app_expected, "app_notes_shown": app_shown,
            "explanation": _explanation(run),
            "report_saved": run.get("report_saved") if isinstance(run.get("report_saved"), bool) else None,
            "accepted_at": _time(_dict(run.get("approved")).get("at"))}          # never the owner's reason


def accepted_words(at):
    """The line under the headline, for AT, a time the view checked: "Accepted by the owner on 1 Jan 2027, 18:00
    UTC.", or "" without it."""
    if not at:
        return ""
    t = settings.unstamp(at.replace(":", ""))
    return f"Accepted by the owner on {t.day} {t:%b %Y, %H:%M} UTC."


def _photo_count(checks, key, otherwise):
    """The photo_files check's own count KEY ("actual": how many came back whole; "expected": of how many), only
    if it ran. The facts count photos kept in the database too, which have no file to check."""
    found = [_count(c.get(key)) for c in checks if c["id"] == "photo_files" and c.get("status") in ("pass", "fail")]
    return found[0] if found and found[0] is not None else otherwise


def _app_notes(checks):
    """(expected, shown): the app_opens check's own two numbers, only if it passed or failed with both."""
    found = [(_count(c.get("expected")), _count(c.get("actual"))) for c in checks
             if c["id"] == "app_opens" and c.get("status") in ("pass", "fail")]
    return found[0] if found and None not in found[0] else (None, None)


def _explanation(run):
    """None (nothing shown) unless a bad night asked the model; then {"text": ...}, None meaning "Explanation
    unavailable". The text is checked again here, against the same facts: the record is not trusted."""
    if run.get("verdict") == "recoverable" or run.get("explanation") is None:
        return None
    text = _dict(run["explanation"]).get("text")
    return {"text": text if model.acceptable(text, model.facts(run)) else None}


def state(owner=False):
    """What /api/state says. The OWNER page's also has the run's ID, which "This is expected" sends back."""
    now = settings.now()
    run = ledger.latest(HEADLINE_KINDS)
    view = public_view(run, now)
    if owner:
        run_id = (run or {}).get("run_id")
        view["run_id"] = run_id if isinstance(run_id, str) and settings.RECORD_NAME.match(run_id + ".json") else None
    try:
        schedule = {"nights": ledger.nights(), "overdue": ledger.overdue(now),
                    "next_run_at": ledger.iso(verdict.next_run(now, ledger.done_tonight(now)))}
    except (ValueError, KeyError, TypeError, AttributeError):     # config.json can't be read: say nothing about it
        schedule = {"nights": [], "overdue": None, "next_run_at": None}
    return {**view, **schedule}


TOKEN = secrets.token_urlsafe(32)        # the owner page carries it; new each time the service starts
OWNER = re.compile(r"\{\{owner\}\}(.*?)\{\{/owner\}\}", re.S)       # the owner's parts of the page
STEP_NAMES = ("start", "download", "restore", "restore_db", "unpack_files", "checks", "swap")
FINAL = ("done", "error", "unknown")      # never asked again
SEND_BY_S = 120                           # after this long since the press, nothing is sent: the owner gave up
FAILED = "The restore failed."
BUSY = "A restore is already running. Wait for its result."
RESTARTED = ("The restore service was restarted, so the result is not known. Open the notes app to see. "
             "If a swap was half done, it was undone.")
PAGE_RESTARTED = "The page was restarted before the restore was sent, or just after. Open the notes app to see."
REFUSALS = {"none": "No backup has been proven yet, so there is nothing to restore. Nothing was sent.",
            "unreadable": "The last good record in Box can't be read. Nothing was sent.",
            "box": "Box can't be reached right now. Nothing was sent.",
            "busy": "A restore or a backup is already running on the notes app.",
            "asleep": "The restore service on the notes app did not answer. Nothing was sent.",
            "refused": "The restore service on the notes app did not answer.",
            "late": "This took too long, so nothing was sent. Press Restore again."}
WORDS = {FAILED, RESTARTED, PAGE_RESTARTED, *REFUSALS.values(), *recipe.ERRORS.values()}   # all a job may say
LOCK = threading.RLock()                 # the owner's last restore: one press at a time, and its record
CHECKING = "The backup is still being checked. Wait for its result."


class Refused(Exception):
    """Restore was not asked for: the demo-app service was sent nothing, or refused it. The message is fixed words."""


def _demo(method, path, body=None):
    """(status, body) from the restore service on demo-app, or (None, b"") if it doesn't answer."""
    request = urllib.request.Request(settings.RESTORE_URL + path, data=body, method=method,
                                     headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=settings.HTTP_TIMEOUT_S) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        with e:
            return e.code, e.read()
    except (OSError, http.client.HTTPException):         # also an answer cut short
        return None, b""


def ask_restore(last_good, job_id, pressed):
    """Asks demo-app to restore the backup of LAST_GOOD, the record just read from Box, with exactly its hashes,
    recipe and counts, as the job JOB_ID. Wakes the service first, and sends nothing if the press (PRESSED, a
    time.monotonic()) is more than SEND_BY_S ago. Refused if it was not started. No answer or a 5xx: it may run."""
    deadline = time.monotonic() + settings.WAKE_PATIENCE_S
    while _demo("GET", "/health")[0] != 200:
        if time.monotonic() > deadline:
            raise Refused(REFUSALS["asleep"])
        time.sleep(settings.POLL_S)
    if time.monotonic() - pressed > SEND_BY_S:
        raise Refused(REFUSALS["late"])
    body = json.dumps({"backup_id": last_good["backup_id"], "dump_sha256": last_good["dump_sha256"],
                       "files_sha256": last_good["files_sha256"], "recipe": last_good.get("recipe", recipe.DEFAULT),
                       "expected": {"tables": last_good["tables"]}, "job_id": job_id}).encode()
    status, _ = _demo("POST", "/restore", body)
    if status == 409:
        raise Refused(REFUSALS["busy"])
    if status is not None and status != 202 and status < 500:
        raise Refused(REFUSALS["refused"])


def _shown(state, error=None, live_untouched=False):
    return {"state": state, "step": None, "steps": [], "error": error, "live_untouched": live_untouched}


def _clean(answer, states):
    """ANSWER with each part checked or made of fixed words. Parts that can't be read are None."""
    answer = _dict(answer)
    steps = answer.get("steps") if isinstance(answer.get("steps"), list) else []
    error = answer.get("error")
    return {"state": answer.get("state") if answer.get("state") in states else None,
            "step": answer.get("step") if answer.get("step") in STEP_NAMES else None,
            "steps": [{"name": s["name"], "seconds": _number(s.get("seconds"))} for s in steps
                      if isinstance(s, dict) and s.get("name") in STEP_NAMES],
            "error": None if error is None else error if error in WORDS else FAILED,
            "live_untouched": answer.get("live_untouched") is True}


def restore_progress(job_id):
    """The job's progress, as the restore service says it."""
    status, body = _demo("GET", f"/restore/{job_id}")
    if status == 404:                         # the service was restarted: its start repaired any half-done swap
        return _shown("unknown", RESTARTED)
    try:
        answer = json.loads(body) if status == 200 else {}
    except ValueError:
        answer = {}
    return _clean(answer, ("running", "done", "error"))


def _restore(job_id, pressed):
    """Asks for the restore JOB_ID, or Refused. It uses the record in Box, read now, never the page's copy."""
    try:
        record = ledger.last_good()
        if record is None:
            raise Refused(REFUSALS["none"])
        ask_restore(record, job_id, pressed)
    except ledger.LastGoodUnreadable:
        raise Refused(REFUSALS["unreadable"])
    except box.BoxError:
        raise Refused(REFUSALS["box"])


def _job_path():
    return os.path.join(settings.BASE, "restore.json")


def _load():
    """The owner's last restore, as the last start of this service left it: {"id", "shown"}, or {}. One that
    was still being asked for may have been sent or not."""
    try:
        with open(_job_path()) as f:
            saved = json.load(f)
        if not (isinstance(saved["id"], str) and isinstance(saved["shown"], dict)):
            return {}
    except (OSError, ValueError, KeyError, TypeError):
        return {}
    shown = _clean(saved["shown"], ("asking", "running") + FINAL)
    if shown["state"] is None:
        return {}
    job = {"id": saved["id"], "shown": shown}
    if shown["state"] == "asking":
        job["shown"] = _shown("unknown", PAGE_RESTARTED)
        settings.write_json(_job_path(), job)
    return job


def _keep(job, job_id, shown):
    """SHOWN is now what is known of the job JOB_ID, also after a restart of this service. A final state stays."""
    with LOCK:
        if job.get("id") == job_id and job["shown"]["state"] not in FINAL:
            job["shown"] = shown
            settings.write_json(_job_path(), job)


def _ask(job, job_id, pressed):
    """In the background, so the press is answered at once: Box may take minutes, and Fly ends a request at 100 s."""
    try:
        _restore(job_id, pressed)
        shown = _shown("running")
    except Refused as e:
        shown = _shown("error", str(e), live_untouched=True)
    except Exception as e:                                 # it may have been sent: say nothing about the live app
        print(f"restore {job_id}: {e!r}", file=sys.stderr, flush=True)
        shown = _shown("error", FAILED)
    _keep(job, job_id, shown)


def _expect(asked, run_id, reason):
    """"This is expected", in the background as Restore: Box may take minutes. ASKED, in memory only, says how it
    went."""
    try:
        ledger.approve(run_id, reason)
        shown = {"state": "done", "error": None}
    except ledger.Refused as e:
        shown = {"state": "error", "error": str(e)}
    except Exception as e:                                 # the details only here, never on the page
        print(f"expected {run_id!r}: {e!r}", file=sys.stderr, flush=True)
        shown = {"state": "error", "error": "That did not work."}
    with LOCK:
        asked.update(shown)


def handler(mode):
    job = _load() if mode == "owner" else {}  # the owner's last restore
    asked = {}                                # the owner's last "This is expected", since this service started

    class Handler(BaseHTTPRequestHandler):
        timeout = settings.REQUEST_TIMEOUT_S

        def do_GET(self):
            path = self.path.split("?")[0]
            if path == "/healthz":
                self._send(200, "ok\n")
            elif path == "/api/state":
                self._answer(200, state(mode == "owner"))
            elif path == "/preview.png":
                with open(PREVIEW, "rb") as f:
                    self._send(200, f.read(), {"Content-Type": "image/png"})
            elif path == "/api/restore" and mode == "owner":
                with LOCK:
                    job_id, shown = job.get("id"), job.get("shown", {})
                if shown.get("state") not in (None, "asking") + FINAL:     # running: ask the restore service
                    shown = restore_progress(job_id)
                    if shown["state"]:
                        _keep(job, job_id, shown)
                self._answer(200, shown)
            elif path == "/api/expected" and mode == "owner":
                with LOCK:
                    shown = dict(asked)
                self._answer(200, shown)
            elif path == "/":
                with open(PAGE) as f:
                    page = f.read()
                # The buttons and the token are only ever in the owner's page.
                page = OWNER.sub(lambda m: m[1].replace("{{token}}", TOKEN) if mode == "owner" else "", page)
                shown = state()                                       # the page also works without JavaScript
                page = page.replace("{{headline}}", html.escape(shown["headline"]))
                page = page.replace("{{accepted}}", html.escape(accepted_words(shown.get("accepted_at"))))
                page = page.replace("{{planted_hidden}}", "" if shown.get("planted") else " hidden")
                page = page.replace("{{overdue_hidden}}", "" if shown.get("overdue") else " hidden")
                page = page.replace("{{report_hidden}}", "" if shown.get("report_saved") is False else " hidden")
                explained = shown.get("explanation")
                page = page.replace("{{explanation_hidden}}", "" if explained else " hidden")
                page = page.replace("{{explanation_note_hidden}}", "" if explained and explained["text"] else " hidden")
                page = page.replace("{{explanation}}", html.escape(            # last: the text is the model's
                    (explained["text"] or "Explanation unavailable.") if explained else ""))
                self._send(200, page, {"Content-Type": "text/html; charset=utf-8"})
            else:
                self._send(404, "Not found.\n")

        def do_POST(self):
            if mode != "owner":
                return self._refuse()
            given = self.headers.get("X-Token", "").encode("utf-8", "replace")
            if not hmac.compare_digest(given, TOKEN.encode()) or self.headers.get("Sec-Fetch-Site") != "same-origin":
                return self._answer(403, {"error": "This request did not come from the owner page."})
            try:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
            except ValueError:
                body = None
            if self.path == "/api/drill":
                # Detached, so it outlives this request; the drill's own lock refuses a second one.
                subprocess.Popen([sys.executable, "-m", "agent.night", "--kind", "manual"], cwd=ROOT,
                                 start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
                return self._answer(202, {})
            if self.path == "/api/expected":
                return self._expected(body)
            if self.path != "/api/restore":
                return self._answer(404, {"error": "Not found."})
            if not (isinstance(body, dict) and body.get("type_name") == "memos"):
                return self._answer(400, {"error": "Type memos to restore."})
            job_id = secrets.token_hex(8)
            with LOCK:
                if job.get("shown", {}).get("state") in ("asking", "running"):
                    return self._answer(409, {"error": BUSY})
                job.update(id=job_id, shown=_shown("asking", live_untouched=True))
                settings.write_json(_job_path(), job)
            threading.Thread(target=_ask, args=(job, job_id, time.monotonic()), daemon=True).start()
            self._answer(202, {})

        def _expected(self, body):
            """Checks the press of "This is expected", then asks for it in the background."""
            if not (isinstance(body, dict) and ledger.reason(body.get("reason"))):
                return self._answer(400, {"error": ledger.REFUSED["reason"]})
            if not isinstance(body.get("run_id"), str):
                return self._answer(400, {"error": ledger.REFUSED["newer"]})
            with LOCK:
                if asked.get("state") == "asking":
                    return self._answer(409, {"error": CHECKING})
                asked.update(state="asking", error=None, run_id=body["run_id"])     # the answer is about this one
            threading.Thread(target=_expect, args=(asked, body["run_id"], body["reason"]), daemon=True).start()
            self._answer(202, {})

        def _answer(self, status, answer):
            self._send(status, json.dumps(answer, allow_nan=False), {"Content-Type": "application/json"})

        def __getattr__(self, name):
            # Every method but GET, also ones nobody has heard of (the default answer would be 501).
            if name.startswith("do_"):
                return self._refuse
            raise AttributeError(name)

        def _refuse(self):
            self._send(405, "Only GET is allowed here.\n", {"Allow": "GET"})

        def _send(self, status, text, headers=None):
            body = text if isinstance(text, bytes) else text.encode()
            self.send_response(status)
            for key, value in {"Content-Type": "text/plain; charset=utf-8", **(headers or {})}.items():
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

    return Handler


def serve(mode, port):
    ThreadingHTTPServer((settings.LISTEN_HOST, port), handler(mode)).serve_forever()


def main(argv):
    parser = argparse.ArgumentParser(prog="agent.web")
    parser.add_argument("mode", choices=["public", "owner"])
    parser.add_argument("port", type=int)
    args = parser.parse_args(argv)
    serve(args.mode, args.port)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
