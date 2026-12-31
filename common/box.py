"""The only code that talks to Box, through Fly's connection: python3 -m common.box probe."""
import argparse
import hashlib
import http.client
import json
import secrets
import sys
import time
import typing
import urllib.request

from common import settings


class BoxError(Exception):
    """Box said something we can't use."""


class BoxUnavailable(BoxError):
    """Box, or the way to it, didn't answer in time."""


class BoxSignin(BoxError):
    """Box refused us, or there is no Box connection. Waiting won't help."""


class TransferFailed(BoxError):
    """A download didn't match Box's own SHA-1, twice."""


# What a connection that is down or cut off can give instead of an answer.
NO_ANSWER = (OSError, http.client.HTTPException)


def base():
    """Box's address on Fly's connection, looked up every time: the gateway list's api.box.com entry."""
    try:
        with urllib.request.urlopen(settings.GATEWAY_URL, timeout=settings.HTTP_TIMEOUT_S) as r:
            found = json.loads(r.read())["connections"]
        entries = [e for e in found if e.get("upstream_host") == "api.box.com" and e.get("gateway_base_url")]
    except (*NO_ANSWER, ValueError, KeyError, TypeError, AttributeError) as e:
        raise BoxUnavailable(f"the list of connections could not be read: {e}")
    if not entries:
        raise BoxSignin("there is no Box connection for this Sprite")
    return entries[0]["gateway_base_url"].rstrip("/")


class Conflict(BoxError):
    """409: the name is taken. info is Box's answer."""

    def __init__(self, info):
        super().__init__("the name is already in use")
        self.info = info if isinstance(info, dict) else {}


def call(method, path, body=None, headers=None, ok=(200, 201), patience=None):
    """Box's answer to one request, waiting while Box is down. Send no Authorization header: the connection
    adds it. A request may get through although its answer is lost, so every caller must allow a repeat."""
    patience = settings.BOX_PATIENCE_S if patience is None else patience
    deadline, backoff = time.monotonic() + patience, settings.BOX_FIRST_WAIT_S
    while True:
        try:
            status, answer, retry_after = _once(method, path, body, headers)
            # 202: just uploaded, not ready. 429: too many. 500 oauth_unreachable: the sign-in is being renewed.
            if status not in ok and (status in (202, 429) or status >= 500):
                problem = f"answer {status}"
            else:
                break
        except (*NO_ANSWER, BoxUnavailable) as e:
            problem, retry_after = str(e), None
        wait = retry_after if retry_after is not None else backoff
        if time.monotonic() + wait > deadline:
            raise BoxUnavailable(f"Box did not answer in {patience:g} s: {problem}")
        time.sleep(wait)
        backoff = min(backoff * 2, settings.BOX_LONGEST_WAIT_S)
    if status in ok:
        return answer
    if status in (401, 403, 404):         # no sign-in, a path that isn't allowed, or nothing there: waiting won't help
        raise BoxSignin(f"Box answered {status} to {method} {path.split('?')[0]}")
    if status == 409:
        raise Conflict(_json(answer))
    raise BoxError(f"Box answered {status} to {method} {path.split('?')[0]}")


def _once(method, path, body, headers):
    """Status, body and Retry-After in seconds (None if not given or unreadable)."""
    request = urllib.request.Request(base() + path, data=body, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(request, timeout=settings.BOX_TIMEOUT_S) as r:
            return r.status, r.read(), _seconds(r.headers.get("Retry-After"))
    except urllib.error.HTTPError as e:
        with e:
            return e.code, e.read(), _seconds(e.headers.get("Retry-After"))


def _seconds(text):
    try:
        seconds = float(text)
    except (TypeError, ValueError):
        return None
    return seconds if 0 <= seconds < float("inf") else None


def _json(answer):
    try:
        return json.loads(answer)
    except ValueError:
        raise BoxError("Box's answer could not be read")


def folder(name, parent_id):
    """The ID of the folder NAME in PARENT_ID, made if it isn't there."""
    body = json.dumps({"name": name, "parent": {"id": parent_id}}).encode()
    try:
        return _json(call("POST", "/2.0/folders", body, {"Content-Type": "application/json"}, ok=(201,)))["id"]
    except Conflict as e:
        taken = (e.info.get("context_info") or {}).get("conflicts")    # a list, for folders
        found = [c for c in taken if isinstance(c, dict) and c.get("type") == "folder"] if isinstance(taken, list) else []
        if not found:
            raise BoxError(f"{name!r} is taken by something that isn't a folder")
        return found[0]["id"]


def download(file_id, size, sha1):
    """The file's bytes, in parts of at most BOX_PART_BYTES. They must match Box's own SHA-1: one more try,
    then TransferFailed."""
    for _ in range(2):
        data = b"".join(_part(file_id, start, min(start + settings.BOX_PART_BYTES, size), size)
                        for start in range(0, size, settings.BOX_PART_BYTES)) if size else _part(file_id, 0, 0, 0)
        if len(data) == size and hashlib.sha1(data).hexdigest() == sha1:
            return data
    raise TransferFailed(f"file {file_id} did not match Box's SHA-1, twice")


def _part(file_id, start, end, size):
    """Bytes start to end (not included). The whole file goes without a Range header."""
    if start == 0 and end == size:
        return call("GET", f"/2.0/files/{file_id}/content")
    return call("GET", f"/2.0/files/{file_id}/content", headers={"Range": f"bytes={start}-{end - 1}"}, ok=(206,))


PAGE = 1000


def items(folder_id):
    """Everything in a folder, page by page."""
    found = []
    while True:
        page = _json(call("GET", f"/2.0/folders/{folder_id}/items?limit={PAGE}&offset={len(found)}"
                                 "&fields=id,type,name,size,sha1,created_at"))
        entries = page.get("entries") if isinstance(page, dict) else None
        if not isinstance(entries, list) or not all(isinstance(e, dict) for e in entries):
            raise BoxError("Box's list of a folder could not be read")
        found += entries
        if not entries or len(found) >= page.get("total_count", 0):     # an empty page ends a stale count
            return found


def _find(parent_id, name, kind="folder"):
    """The ID of NAME in PARENT_ID, or None. Box ignores case in names, so we do too."""
    for entry in items(parent_id):
        if entry.get("type") == kind and str(entry.get("name", "")).lower() == name.lower():
            return entry["id"]
    return None


class Backup(typing.NamedTuple):
    backup_id: str       # the folder's name, a time stamp
    folder_id: str
    files: dict          # name: Box's entry
    finished: bool       # only a folder with manifest.json is a finished backup


def backups():
    """Every backup folder, newest first. Reading never makes a folder."""
    root = _find("0", settings.BOX_ROOT)
    folder = root and _find(root, "backups")
    if not folder:
        return []
    found = []
    for entry in items(folder):
        try:
            settings.unstamp(entry.get("name"))
        except ValueError:
            continue                      # not one of ours
        if entry.get("type") == "folder":
            files = {f["name"]: f for f in items(entry["id"]) if f.get("type") == "file"}
            found.append(Backup(entry["name"], entry["id"], files, "manifest.json" in files))
    return sorted(found, key=lambda b: b.backup_id, reverse=True)


def upload(folder_id, name, data):
    """Box's entry for the new file NAME in FOLDER_ID. Never replaces anything."""
    if len(data) > settings.MAX_FILE_BYTES:
        raise ValueError(f"{name} is {len(data)} bytes, over the limit of {settings.MAX_FILE_BYTES}; nothing was sent")
    sha1 = hashlib.sha1(data).hexdigest()
    boundary = secrets.token_hex(16)
    attributes = json.dumps({"name": name, "parent": {"id": folder_id}})
    body = (f'--{boundary}\r\nContent-Disposition: form-data; name="attributes"\r\n\r\n{attributes}\r\n'
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="upload"\r\n'
            f'Content-Type: application/octet-stream\r\n\r\n').encode() + data + f"\r\n--{boundary}--\r\n".encode()
    headers = {"Content-Type": f"multipart/form-data; boundary={boundary}", "Content-MD5": sha1}   # Box wants SHA-1 here
    try:
        return _json(call("POST", "/upload/files/content", body, headers, ok=(201,)))["entries"][0]
    except Conflict as e:
        taken = (e.info.get("context_info") or {}).get("conflicts")     # one object, for files
        if isinstance(taken, list):
            taken = taken[0] if taken else None
        if isinstance(taken, dict) and taken.get("type") == "file" and taken.get("sha1") == sha1:
            return taken                       # an earlier try got through
        raise BoxError(f"{name!r} is already in Box with other contents; it is never replaced")


def probe():
    """Adds a 1 MB file to probe/, reads it back and compares. Never touches a backup."""
    name = f"probe-{settings.stamp(settings.now())}-{secrets.token_hex(3)}.bin"     # a new name every time
    data = secrets.token_bytes(1024 * 1024)
    try:
        folder_id = folder("probe", folder(settings.BOX_ROOT, "0"))
        entry = upload(folder_id, name, data)
        print(f"stored    probe/{name}, {len(data)} bytes")
        download(entry["id"], len(data), hashlib.sha1(data).hexdigest())
    except BoxError as e:
        print(f"FAILED    {type(e).__name__}: {e}")
        return 1
    print("read back SHA-1 matches")
    return 0


def main(argv):
    parser = argparse.ArgumentParser(prog="common.box")
    parser.add_argument("command", choices=["probe"])
    parser.parse_args(argv)
    return probe()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
