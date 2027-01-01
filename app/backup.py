"""The 02:00 backup on demo-app: python3 -m app.backup. Dump and counts from one moment, photos, then Box."""
import json
import os
import sys
import tarfile
import tempfile

from common import box, memos, pg, settings

DUMP, FILES = "memos.dump", "files.tar.gz"


def make(workdir, db="memos", tamper=None):
    """Builds memos.dump and files.tar.gz in WORKDIR and gives the manifest. TAMPER is called on the dump
    before it is hashed (only ops/demo.py passes it, to plant a fault)."""
    dump = os.path.join(workdir, DUMP)
    taken = pg.snapshot_dump(pg.env(db, "memos"), dump)
    if tamper:
        tamper(dump)
    files = os.path.join(workdir, FILES)
    assets = os.path.join(memos.data_dir(), "assets")
    with tarfile.open(files, "w:gz") as tar:          # only assets/: with the thumbnails, missing photos still show
        if os.path.isdir(assets):                     # Memos makes it only with the first photo
            tar.add(assets, arcname="assets")
    return {"format": 1, "backup_id": taken["taken_at"].replace(":", ""), "taken_at": taken["taken_at"],
            "app": "memos", "app_version": memos.version(), "server_version": taken["server_version"],
            "dump": _file(dump), "files": _file(files), "tables": taken["tables"], "facts": taken["facts"]}


def _file(path):
    return {"name": os.path.basename(path), "bytes": os.path.getsize(path), "sha256": pg.sha256(path)}


def send(workdir, manifest, note=None):
    """Uploads to a new folder backups/<backup_id>: the dump, the files, then manifest.json last, because only
    a folder with a manifest is a finished backup. NOTE, if given, goes just before it as PLANTED.txt (only
    ops/demo.py gives one). Nothing is sent if a file is too big."""
    data = []
    for name in (DUMP, FILES):
        with open(os.path.join(workdir, name), "rb") as f:
            data.append((name, f.read()))
    if note is not None:
        data.append(("PLANTED.txt", note.encode()))
    data.append(("manifest.json", json.dumps(manifest, indent=1).encode()))
    for name, content in data:
        if len(content) > settings.MAX_FILE_BYTES:
            raise ValueError(f"{name} is {len(content)} bytes, over the limit of {settings.MAX_FILE_BYTES}")
    folder = box.folder(manifest["backup_id"], box.folder("backups", box.folder(settings.BOX_ROOT, "0")))
    for name, content in data:
        box.upload(folder, name, content)


def main(argv):
    with settings.Awake(), tempfile.TemporaryDirectory() as work:
        try:
            manifest = make(work, settings.MEMOS_DB)
            print(f"dump {manifest['dump']['bytes']} bytes, files {manifest['files']['bytes']} bytes, "
                  f"{manifest['facts']['notes']} notes, {manifest['facts']['photos']} with photos")
            send(work, manifest)
        except (pg.PgError, box.BoxError, OSError, ValueError) as e:
            print(f"Backup FAILED: {type(e).__name__}: {e}")
            return 1
        print(f"uploaded backups/{manifest['backup_id']} (3 files)")
    print("Backup finished.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
