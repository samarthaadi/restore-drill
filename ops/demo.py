"""Fills the notes app for the demo, and plants a broken backup. Runs on demo-app:
python3 -m ops.demo seed --notes 240 --photos 20, and python3 -m ops.demo cut_off."""
import argparse
import base64
import datetime
import os
import secrets
import struct
import sys
import tempfile
import zlib

from app import backup
from common import box, memos, pg, settings

SECRET_WORD = "heliotrope-ledger"         # in some notes; must never appear outside the app, the bench and Box


def png(n):
    """A small, real PNG picture that is different for each n."""
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    rows = b"".join(b"\0" + bytes([(n * 37 + x * y) % 256 for x in range(3 * 8)]) for y in range(8))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 8, 8, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


def create_owner(url):
    """The account owner, with a random password readable only in OWNER_PASSWORD. False if Memos is set up."""
    if not memos.call(url, "/api/instance/profile").get("needsSetup"):
        print("STOP: Memos already has an account, so none was made.")
        return False
    password = secrets.token_urlsafe(18)
    fd = os.open(settings.OWNER_PASSWORD, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(password + "\n")
    memos.call(url, "/api/users", {"username": "owner", "password": password, "displayName": "Owner"})
    print(f"made the account owner; its password is in {settings.OWNER_PASSWORD}")
    return True


def seed(notes, photos):
    """NOTES notes dated over the past days, the first PHOTOS with a photo, then sign-ups off. Works with a
    token of its own, added only if the account has none, and removed at the end."""
    url, db = settings.MEMOS_URL, settings.MEMOS_DB
    try:
        token = memos.add_token(db, live=True)
    except LookupError:
        print("STOP: Memos has no account yet. Create it, or use --create-owner.")
        return 1
    if token is None:
        print("STOP: the account already has a token, so nothing was changed. Remove it in Memos and try again.")
        return 1
    try:
        names = [memos.call(url, "/api/attachments", {"filename": f"photo-{n + 1}.png", "type": "image/png",
                                                      "content": base64.b64encode(png(n)).decode()}, token)["name"]
                 for n in range(photos)]
        now = settings.now()
        for n in range(notes):
            at = now - datetime.timedelta(hours=1) - datetime.timedelta(days=10) * (notes - 1 - n) / max(notes, 1)
            body = {"content": f"Note {n + 1}." + (f" Remember {SECRET_WORD}." if n == notes // 2 else ""),
                    "visibility": "PRIVATE", "createTime": at.strftime("%Y-%m-%dT%H:%M:%SZ")}
            if n < len(names):
                body["attachments"] = [{"name": names[n]}]
            memos.call(url, "/api/memos", body, token)
        memos.call(url, "/api/instance/settings/GENERAL?updateMask=generalSetting.disallowUserRegistration",
                   {"name": "instance/settings/GENERAL", "generalSetting": {"disallowUserRegistration": True}},
                   token, method="PATCH")
    except (OSError, ValueError) as e:
        print(f"STOP: Memos did not take it: {e}")
        return 1
    finally:
        memos.drop_token(db)
    print(f"added {notes} notes, {len(names)} with a photo; sign-ups are off; the token is removed")
    return 0


CUTS = (80, 85, 90, 75)                   # how much of the dump is kept, in percent, in the order tried


def cut_off():
    """A real backup whose dump is cut short after pg_dump and before it is hashed, so everything matches: the
    quick look (pg_restore --list) passes, and only reading it to the end fails. PLANTED.txt says so. The live
    app is only read."""
    kept = []

    def tamper(dump):
        with open(dump, "rb") as f:
            whole = f.read()
        for percent in CUTS:
            with open(dump, "wb") as f:
                f.write(whole[:len(whole) * percent // 100])
            if pg.list_exit(dump) == 0 and pg.read_exit(dump) != 0:
                kept.append(percent)
                return
        raise ValueError(f"no cut of {', '.join(f'{p}%' for p in CUTS)} passes the quick look and fails a restore; "
                         "the dump is too small. Seed more notes. Nothing was uploaded")

    with settings.Awake(), tempfile.TemporaryDirectory() as work:
        try:
            manifest = backup.make(work, settings.MEMOS_DB, tamper=tamper)
            backup.send(work, manifest, note=f"Broken on purpose for the demo by ops.demo cut_off: memos.dump was cut "
                                             f"to its first {kept[0]}% after pg_dump and before it was hashed.\n")
        except (pg.PgError, box.BoxError, OSError, ValueError) as e:
            print(f"STOP: {e}")
            return 1
    print(f"cut       memos.dump to {kept[0]}%, {manifest['dump']['bytes']} bytes; the quick look exits 0")
    print(f"uploaded  backups/{manifest['backup_id']} with PLANTED.txt (planted)")
    return 0


def main(argv):
    parser = argparse.ArgumentParser(prog="ops.demo")
    sub = parser.add_subparsers(dest="command", required=True)
    filling = sub.add_parser("seed")
    filling.add_argument("--notes", type=int, default=240)
    filling.add_argument("--photos", type=int, default=20)
    filling.add_argument("--create-owner", action="store_true")
    sub.add_parser("cut_off", help="upload a backup that is broken on purpose, labelled as planted")
    args = parser.parse_args(argv)
    if args.command == "cut_off":
        return cut_off()
    if args.create_owner and not create_owner(settings.MEMOS_URL):
        return 1
    try:
        return seed(args.notes, args.photos)
    except pg.PgError as e:
        print(f"STOP: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
