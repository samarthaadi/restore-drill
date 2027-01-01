"""The public page: python3 -m agent.web public 8080. It only reads, and changes nothing."""
import argparse
import html
import json
import math
import os
import re
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from agent import ledger, verdict
from common import settings

PAGE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "web", "page.html")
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


def _dict(value):
    return value if isinstance(value, dict) else {}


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
    count = lambda value: value if type(value) is int and value >= 0 else None
    looked = _dict(attempt.get("usual_check")).get("list_exit")
    usual = [] if type(looked) is not int else [{"label": "The backup job said", "says": "finished"},
                                                 {"label": "File in Box", "says": "yes"},
                                                 {"label": "Quick look (pg_restore --list)",
                                                  "says": "fine" if looked == 0 else "failed"}]
    findings = run.get("findings") if isinstance(run.get("findings"), list) else []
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
            "checks": [{"label": LABELS[c["id"]], "status": c.get("status") if c.get("status") in STATUSES else "error"}
                       for c in checks],
            "usual_checks": usual, "findings": [f for f in findings if verdict.finding(f)],
            "stages": [s for s in stages if s["seconds"] is not None],
            "notes_expected": count(expected.get("notes")), "notes_restored": count(restored.get("notes")),
            "photos_expected": count(expected.get("photos")), "photos_opened": None,
            "report_saved": run.get("report_saved") if isinstance(run.get("report_saved"), bool) else None}


def state():
    now = settings.now()
    view = public_view(ledger.latest(HEADLINE_KINDS), now)
    try:
        schedule = {"nights": ledger.nights(), "overdue": ledger.overdue(now),
                    "next_run_at": ledger.iso(verdict.next_run(now, ledger.done_tonight(now)))}
    except (ValueError, KeyError, TypeError, AttributeError):     # config.json can't be read: say nothing about it
        schedule = {"nights": [], "overdue": None, "next_run_at": None}
    return {**view, **schedule}


def handler(mode):
    class Handler(BaseHTTPRequestHandler):
        timeout = settings.REQUEST_TIMEOUT_S

        def do_GET(self):
            path = self.path.split("?")[0]
            if path == "/healthz":
                self._send(200, "ok\n")
            elif path == "/api/state":
                self._send(200, json.dumps(state(), allow_nan=False), {"Content-Type": "application/json"})
            elif path == "/":
                with open(PAGE) as f:
                    page = f.read()
                shown = state()                                       # the page also works without JavaScript
                page = page.replace("{{headline}}", html.escape(shown["headline"]))
                page = page.replace("{{planted_hidden}}", "" if shown.get("planted") else " hidden")
                page = page.replace("{{overdue_hidden}}", "" if shown.get("overdue") else " hidden")
                page = page.replace("{{report_hidden}}", "" if shown.get("report_saved") is False else " hidden")
                self._send(200, page, {"Content-Type": "text/html; charset=utf-8"})
            else:
                self._send(404, "Not found.\n")

        def __getattr__(self, name):
            # Every method but GET, also ones nobody has heard of (the default answer would be 501).
            if name.startswith("do_"):
                return self._refuse
            raise AttributeError(name)

        def _refuse(self):
            self._send(405, "Only GET is allowed here.\n", {"Allow": "GET"})

        def _send(self, status, text, headers=None):
            body = text.encode()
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
    parser.add_argument("mode", choices=["public"])          # the owner page comes in slice 4
    parser.add_argument("port", type=int)
    args = parser.parse_args(argv)
    serve(args.mode, args.port)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
