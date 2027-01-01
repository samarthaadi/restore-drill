"""Starts Memos and talks to it, for the live app and for a restored copy: python3 -m common.memos serve."""
import hashlib
import http.client
import json
import os
import re
import secrets
import subprocess
import sys
import time
import typing
import urllib.error
import urllib.parse
import urllib.request

from common import pg, settings


class Copy(typing.NamedTuple):
    proc: subprocess.Popen
    url: str
    db: str
    data_dir: str


def _env(db, data_dir, addr, port):
    host = os.environ.get("PGHOST", "/var/run/postgresql")
    dsn = f"host={host} port={os.environ.get('PGPORT', '5432')} user=memos dbname={db} sslmode=disable"
    return {**os.environ, "MEMOS_DRIVER": "postgres", "MEMOS_DSN": dsn, "MEMOS_DATA": data_dir,
            "MEMOS_ADDR": addr, "MEMOS_PORT": str(port)}


KILLED = "Memos was killed from outside"         # a negative exit code, as from the out-of-memory killer


class Ended(RuntimeError):
    """Memos ended by itself before it answered (start() raises a plain RuntimeError if it was too slow or killed)."""


def start(db, data_dir, port):
    """A Memos on DB and DATA_DIR at 127.0.0.1:PORT, once it answers. It never applies a configuration."""
    os.makedirs(data_dir, exist_ok=True)
    env = _env(db, data_dir, "127.0.0.1", port) | {"MEMOS_CONFIG_APPLY": "off"}
    proc = subprocess.Popen([settings.MEMOS], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            stdin=subprocess.DEVNULL)
    copy = Copy(proc, f"http://127.0.0.1:{port}", db, data_dir)
    deadline = time.monotonic() + settings.MEMOS_START_S
    while proc.poll() is None and time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(copy.url + "/healthz", timeout=1) as r:
                if r.status == 200:
                    return copy
        except (OSError, http.client.HTTPException):         # an answer that can't be read: not up yet
            time.sleep(0.05)
    if proc.poll() is not None:
        if proc.returncode < 0:
            raise RuntimeError(KILLED)
        raise Ended("Memos ended by itself at the start")
    stop(copy)
    raise RuntimeError(f"Memos did not start within {settings.MEMOS_START_S:g} s")


def stop(copy):
    if copy.proc.poll() is None:
        copy.proc.terminate()
        try:
            copy.proc.wait(5)
        except subprocess.TimeoutExpired:
            copy.proc.kill()
            copy.proc.wait()


def data_dir():
    """The live app's data folder."""
    return settings.MEMOS_DATA


def version():
    """26.11.3, from "memos --version", or None."""
    try:
        done = subprocess.run([settings.MEMOS, "--version"], capture_output=True, text=True,
                              timeout=settings.COMMAND_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError):
        return None
    found = done.returncode == 0 and re.search(r"\d+\.\d+\.\d+", done.stdout)
    return found.group() if found else None


def serve():
    """The live service on demo-app: waits for Postgres (which systemd starts), then becomes Memos."""
    deadline = time.monotonic() + settings.MEMOS_START_S
    while not pg.ready():
        if time.monotonic() > deadline:
            sys.exit(f"Postgres did not answer in {settings.MEMOS_START_S:g} s")
        time.sleep(1)
    env = _env(settings.MEMOS_DB, settings.MEMOS_DATA, settings.LISTEN_HOST, settings.MEMOS_PORT)
    os.execve(settings.MEMOS, [settings.MEMOS], env)


def call(base, path, body=None, token=None, method=None):
    """Memos's answer as JSON. Waits while Memos answers 429 (120 notes a minute) or isn't up yet."""
    headers = {"Content-Type": "application/json"} | ({"Authorization": "Bearer " + token} if token else {})
    data = json.dumps(body).encode() if body is not None else None
    deadline = time.monotonic() + settings.MEMOS_PATIENCE_S
    while True:
        request = urllib.request.Request(base + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=settings.HTTP_TIMEOUT_S) as r:
                return json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            with e:
                if e.code != 429:
                    raise
                wait = float(e.headers.get("Retry-After") or 2)
        except OSError:
            wait = 1
        if time.monotonic() + wait > deadline:
            raise TimeoutError(f"Memos did not answer {path} in {settings.MEMOS_PATIENCE_S:g} s")
        time.sleep(wait)


TOKEN_ID = "restore-drill"
FIRST_ADMIN = """(SELECT id FROM "user" WHERE role = 'ADMIN' AND row_status = 'NORMAL' ORDER BY id LIMIT 1)"""


def add_token(db, live=False):
    """A new token for the first active admin, added by SQL, so no password is needed. On the live app
    (LIVE) only if the account has no tokens yet: None if it has. On the bench it may replace them. It works as
    memos, never as the superuser: a restored dump can hold code, such as a trigger."""
    token = "memos_pat_" + secrets.token_hex(16)
    value = json.dumps({"tokens": [{"tokenId": TOKEN_ID, "tokenHash": hashlib.sha256(token.encode()).hexdigest(),
                                    "description": "restore drill"}]})
    then = "DO NOTHING" if live else "DO UPDATE SET value = excluded.value"
    added = pg.psql(pg.env(db, "memos"), f"""
        INSERT INTO user_setting (user_id, key, value) SELECT {FIRST_ADMIN}, 'PERSONAL_ACCESS_TOKENS', :'value'
          WHERE {FIRST_ADMIN} IS NOT NULL
          ON CONFLICT (user_id, key) {then} RETURNING user_id;""", value=value)
    if not added and not pg.psql(pg.env(db, "memos"), f"SELECT {FIRST_ADMIN};"):
        raise LookupError("there is no account to add a token to")
    return token if added else None


def drop_token(db):
    """Removes our token, and only ours."""
    pg.psql(pg.env(db, "postgres"), """
        DELETE FROM user_setting WHERE key = 'PERSONAL_ACCESS_TOKENS'
           AND jsonb_array_length(value::jsonb -> 'tokens') = 1 AND value::jsonb -> 'tokens' -> 0 ->> 'tokenId' = :'id';
        UPDATE user_setting SET value = jsonb_set(value::jsonb, '{tokens}', (SELECT jsonb_agg(t)
               FROM jsonb_array_elements(value::jsonb -> 'tokens') t WHERE t ->> 'tokenId' <> :'id'))::text
         WHERE key = 'PERSONAL_ACCESS_TOKENS'
           AND value::jsonb -> 'tokens' @> jsonb_build_array(jsonb_build_object('tokenId', :'id'));""", id=TOKEN_ID)


# The notes GET /api/memos lists for FIRST_ADMIN, measured on 26.11.3: comments too, in a space or not, dated in the
# future or not; only not archived, only with a creator that exists; the admin's own in any visibility, anyone
# else's only if public or protected.
LISTED_SQL = f"""SELECT count(*) FROM memo m WHERE m.row_status = 'NORMAL'
  AND EXISTS (SELECT 1 FROM "user" u WHERE u.id = m.creator_id)
  AND (m.creator_id = {FIRST_ADMIN} OR m.visibility IN ('PUBLIC', 'PROTECTED'));"""
PAGE_SIZE = 1000            # the most Memos gives in one page (measured); the rest come with nextPageToken
NO_ADMIN = "the notes were not listed, because there is no active admin"


def _object(answer):
    if not isinstance(answer, dict):
        raise ValueError("the answer is not a JSON object")
    return answer


def check_app(copy, facts, token, expected):
    """What the restored COPY shows, for the app_opens check: {"status": pass or fail, "detail", "expected",
    "actual"}. FACTS are the copy's (None if they couldn't be read); TOKEN is ours for FIRST_ADMIN and EXPECTED the
    count of LISTED_SQL, each None if there is no one to list the notes as or it couldn't be made. With 0 active
    admins only /healthz is asked. Only counts are kept from Memos's answers. Raises what urllib and call() raise
    when Memos doesn't answer as it should, http.client.HTTPException or ValueError for an answer that can't be
    read, and LookupError if the app is set up but there is no TOKEN."""
    with urllib.request.urlopen(copy.url + "/healthz", timeout=settings.HTTP_TIMEOUT_S) as r:
        r.read()
    if facts is not None and facts["active_admins"] == 0:
        return {"status": "pass", "detail": NO_ADMIN, "expected": None, "actual": None}
    if _object(call(copy.url, "/api/instance/profile")).get("needsSetup") is not False:
        return {"status": "fail", "detail": "the app asks to be set up", "expected": None, "actual": None}
    if token is None:
        raise LookupError("there is no token to list the notes with")
    shown, page = 0, ""
    while True:
        query = urllib.parse.urlencode({"pageSize": PAGE_SIZE} | ({"pageToken": page} if page else {}))
        answer = _object(call(copy.url, "/api/memos?" + query, token=token))
        listed = answer.get("memos", [])
        if not isinstance(listed, list):
            raise ValueError("memos is not a list")
        shown += len(listed)
        page = answer.get("nextPageToken")
        if not page:
            break
    return {"status": "pass" if shown == expected else "fail", "detail": f"{shown} of {expected} notes and comments",
            "expected": expected, "actual": shown}


if __name__ == "__main__" and sys.argv[1:] == ["serve"]:
    serve()
