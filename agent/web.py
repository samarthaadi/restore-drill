"""The public page, as plain text: python3 -m agent.web public 8080. It only reads, and changes nothing."""
import argparse
import datetime
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from agent import ledger
from common import settings


def _view(run):
    """The only fields the page may use. Nothing else from the record reaches it."""
    attempt = (run.get("attempts") or [{}])[-1]
    wipe, isolation = attempt.get("wipe") or {}, attempt.get("isolation") or {}
    return {"finished_at": run.get("finished_at"), "reason": run.get("reason"), "planted": run.get("planted"),
            "wiped": bool(wipe), "new_instance": wipe.get("new_instance") is True,
            "marker_gone": wipe.get("marker_gone") is True, "seconds": wipe.get("seconds"),
            "internet": isolation.get("internet"), "connections": isolation.get("connections")}


def public_text(run, now):
    if run is None:
        return "Nothing has been tested yet.\n"
    try:
        v = _view(run)
        text = _text(v, now)
    except (AttributeError, TypeError, ValueError):      # an odd record must not take the page down
        return "The last result could not be read.\n"
    if not v["planted"]:
        return text
    # Only fixed words: the record's own value never reaches the page.
    if v["planted"] == "no_wipe":
        return "Planted by us for the demo: the wipe was skipped on purpose. " + text
    return "Planted by us for the demo. " + text


def _text(v, now):
    """Only reason "ok" with every fact good reads as a success. Anything else ends in a fixed failure sentence."""
    finished = datetime.datetime.strptime(v["finished_at"], "%Y-%m-%dT%H:%M:%SZ")
    ago = int((now - finished.replace(tzinfo=datetime.timezone.utc)).total_seconds())
    if v["reason"] == "interrupted":
        return f"Test machine checked {ago} seconds ago. The last check stopped before it finished.\n"
    if v["reason"] == "wipe_not_proven" or not (v["wiped"] and v["marker_gone"] and v["new_instance"]):
        return f"Test machine checked {ago} seconds ago. The wipe could not be proven.\n"
    words = [f"Test machine wiped {ago} seconds ago.", "Marker gone.", "New start."]
    internet, links = v["internet"], v["connections"]
    if internet == "blocked":
        words.append("No internet.")
    elif internet == "open":
        words.append("It could reach the internet.")
    if type(links) is int and links == 0:
        words.append("No connections.")
    elif type(links) is int and links > 0:
        words.append(f"It had {links} connection{'s' if links != 1 else ''}.")
    elif links == -1:
        words.append("Its connections could not be read.")
    seconds = v["seconds"]
    if type(seconds) in (int, float):
        words.append(f"Took {seconds:.1f} seconds.")
    online = internet == "open" or (type(links) is int and links > 0)
    offline = internet == "blocked" and type(links) is int and links == 0
    if online:
        words.append("The test machine was not offline, so nothing was tested on it.")
    elif not offline:
        words.append("Whether the test machine was offline could not be checked, so nothing was tested on it.")
    elif v["reason"] != "ok" or type(seconds) not in (int, float):
        words.append("The last check did not pass.")
    return " ".join(words) + "\n"

def handler(mode):
    class Handler(BaseHTTPRequestHandler):
        timeout = settings.REQUEST_TIMEOUT_S

        def do_GET(self):
            path = self.path.split("?")[0]
            if path == "/healthz":
                self._send(200, "ok\n")
            elif path == "/":
                self._send(200, public_text(ledger.latest(["wipe_check"]), settings.now()))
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
