"""Fills the notes app for the demo, plants a broken backup, and destroys it. Runs on demo-app:
python3 -m ops.demo seed --notes 240 --photos 20, python3 -m ops.demo cut_off, python3 -m ops.demo blank_notes,
and python3 -m ops.demo destroy notes|database --yes-really."""
import argparse
import base64
import datetime
import json
import os
import secrets
import shutil
import struct
import sys
import tempfile
import zlib

from app import backup, restore_service
from common import box, memos, pg, recipe, settings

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

    with backup.lock(), settings.Awake(), tempfile.TemporaryDirectory() as work:     # a backup: never in a restore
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


BLANK_DB = "memos_blank"                  # the scratch copy blank_notes makes, next to the live database


def blank_notes():
    """A real backup of a scratch copy of the live database whose note text is blank, so it restores perfectly and
    only looks wrong. PLANTED.txt says so. The live app is only read; the copy is dropped whatever happens."""
    with backup.lock(), settings.Awake(), tempfile.TemporaryDirectory() as work:     # a backup: never in a restore
        try:
            _drop(BLANK_DB)                                  # left by a run that was killed
            try:
                live = os.path.join(work, "live.dump")
                pg.snapshot_dump(pg.env(settings.MEMOS_DB, "memos"), live)
                pg.create_db(BLANK_DB)
                pg.restore(BLANK_DB, live)
                pg.psql(pg.env(BLANK_DB, "memos"), "UPDATE memo SET content = '';")
                manifest = backup.make(work, BLANK_DB)
                backup.send(work, manifest, note="Broken on purpose for the demo by ops.demo blank_notes: the text of "
                                                 "every note was blanked in a scratch copy of the database, and that "
                                                 "copy was backed up. The live app was not changed.\n")
            finally:
                _drop(BLANK_DB)
        except (pg.PgError, box.BoxError, OSError, ValueError) as e:
            print(f"STOP: {e}")
            return 1
    print(f"blanked   the note text in a copy: {manifest['facts']['empty_notes']} of {manifest['facts']['notes']} "
          "notes have none; the live app is unchanged")
    print(f"uploaded  backups/{manifest['backup_id']} with PLANTED.txt (planted)")
    return 0


def _drop(db):
    pg.psql(pg.env("postgres", "postgres"), 'DROP DATABASE IF EXISTS :"db" WITH (FORCE);', db=db)


def _last_good():
    """True if the Restore button could use the newest last-good record in Box: it has all a restore needs, and
    the backup's folder holds the files with its proven hashes."""
    try:
        folder = box.find_folder(settings.BOX_ROOT, "last-good")
        names = [e for e in box.items(folder) if e["type"] == "file"
                 and settings.RECORD_NAME.match(e["name"])] if folder else []
        if not names:
            return False
        newest = max(names, key=lambda e: settings.record_order(e["name"]))    # as ledger.last_good()
        record = json.loads(box.download(newest["id"], newest["size"], newest["sha1"]))
        request = {"backup_id": record["backup_id"], "dump_sha256": record["dump_sha256"],   # as the agent asks
                   "files_sha256": record["files_sha256"], "recipe": record.get("recipe", recipe.DEFAULT),
                   "expected": {"tables": record["tables"]}}
        if not restore_service.readable(request):
            return False
        restore_service.download(request)
        return True
    except (box.BoxError, restore_service.Stop, ValueError, AttributeError, KeyError, TypeError):
        return False


def destroy(what):
    """The two disasters, on purpose: empty the notes and photos, or remove the whole database. Never during a
    backup or a restore, and never on a half-done swap."""
    try:
        held = backup.lock(wait=False)
    except BlockingIOError:
        print("STOP: a backup or a restore is running on the notes app, so nothing was destroyed. Try again later.")
        return 1
    with held:
        if os.path.exists(backup.swap_record()):
            print("STOP: a restore's swap was cut short and is not repaired yet, so nothing was destroyed. "
                  "Restart the restore service to repair it.")
            return 1
        return _destroy(what)


def _destroy(what):
    if not _last_good():
        print("STOP: there is no last good backup in Box that Restore could use, so nothing was destroyed.")
        return 1
    if what == "notes":
        pg.psql(pg.env(settings.MEMOS_DB, "memos"),
                "TRUNCATE memo, attachment, memo_relation, memo_share, reaction RESTART IDENTITY CASCADE;")
        for folder in ("assets", ".thumbnail_cache"):
            shutil.rmtree(os.path.join(settings.MEMOS_DATA, folder), ignore_errors=True)
        print("destroyed the notes, their photos and their links (planted). Press Restore on the owner page.")
    else:
        pg.psql(pg.env("postgres", "postgres"), 'DROP DATABASE :"db" WITH (FORCE);', db=settings.MEMOS_DB)
        print("destroyed the whole database (planted). Press Restore on the owner page.")
    return 0


def main(argv):
    parser = argparse.ArgumentParser(prog="ops.demo", allow_abbrev=False)    # --yes is not --yes-really
    sub = parser.add_subparsers(dest="command", required=True)
    filling = sub.add_parser("seed")
    filling.add_argument("--notes", type=int, default=240)
    filling.add_argument("--photos", type=int, default=20)
    filling.add_argument("--create-owner", action="store_true")
    sub.add_parser("cut_off", help="upload a backup that is broken on purpose, labelled as planted")
    sub.add_parser("blank_notes", help="upload a backup of a copy with blank note text, labelled as planted")
    breaking = sub.add_parser("destroy", allow_abbrev=False, help="break the live app on purpose")
    breaking.add_argument("what", choices=["notes", "database"])
    breaking.add_argument("--yes-really", action="store_true", required=True)
    args = parser.parse_args(argv)
    if args.command == "cut_off":
        return cut_off()
    if args.command == "blank_notes":
        return blank_notes()
    if args.command == "seed" and args.create_owner and not create_owner(settings.MEMOS_URL):
        return 1
    try:
        return destroy(args.what) if args.command == "destroy" else seed(args.notes, args.photos)
    except pg.PgError as e:
        print(f"STOP: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
