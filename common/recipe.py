"""How a backup becomes a running copy, the same on the bench and in the live restore: a closed list of steps.
And the photo files: the list for the manifest, and the check that every one came back whole."""
import os
import tarfile
import time

from common import pg

DEFAULT = {"format": 1, "postgres_major": 17, "origin": "default",
           "steps": [{"type": "restore_db"}, {"type": "unpack_files"}]}
ORIGINS = ("default", "agent", "person")
LABEL = "Photo files are there and undamaged"
# The only words a restore on demo-app ends with. The owner page shows no others.
ERRORS = {"box": "Box could not be reached. Nothing was changed.",
          "not_in_box": "The backup is not in Box, or not all of it. Nothing was changed.",
          "hash": "The backup in Box is not the one that was proven.",
          "restore": "The backup did not restore. Nothing was changed.",
          "unpack": "The photo archive could not be unpacked. Nothing was changed.",
          "disk": "The disk of the notes app is full. Nothing was changed.",
          "counts": "The restored copy does not have the proven row counts. Nothing was changed.",
          "photos": "Photo files are missing or damaged in the backup. Nothing was changed.",
          "failed": "The restore could not be prepared. Nothing was changed.",
          "stop": "The notes app did not stop. Nothing was changed.",
          "swap": "The swap failed and was undone. The notes app is as it was.",
          "opens": "The restored app did not open, so the swap was undone. The notes app is as it was.",
          "not_answering": "The swap was undone, but the notes app does not answer.",
          "undo": "The swap could not be undone. It is repaired by the next Restore, or when the restore service "
                  "starts again."}


class RecipeRefused(Exception):
    """A recipe that isn't on the closed list."""


def validate(recipe, columns):
    """Raises RecipeRefused unless RECIPE is allowed: restore_db, then unpack_files, nothing else (rewrite_prefix
    comes in slice 9, and COLUMNS, the restored copy's columns, with it)."""
    if not (isinstance(recipe, dict) and set(recipe) == set(DEFAULT) and type(recipe["format"]) is int
            and recipe["format"] == 1 and type(recipe["postgres_major"]) is int and recipe["postgres_major"] == 17
            and recipe["origin"] in ORIGINS and recipe["steps"] == DEFAULT["steps"]):
        raise RecipeRefused("the recipe is not on the closed list")


def run(recipe, db, dump, files, data_dir, on_step):
    """Restores DUMP into the existing database DB and unpacks FILES into DATA_DIR, this machine's own folder.
    ON_STEP(type, seconds) is called after each step."""
    validate(recipe, {})
    for step in recipe["steps"]:
        began = time.monotonic()
        if step["type"] == "restore_db":
            pg.restore(db, dump)
        else:
            os.makedirs(data_dir, exist_ok=True)
            with tarfile.open(files) as tar:
                tar.extractall(data_dir, filter="data")          # refuses anything that would land outside it
        on_step(step["type"], time.monotonic() - began)


def _file(data_dir, reference):
    """The photo's file under DATA_DIR/assets: the part of REFERENCE after its first /assets/ (or a leading
    assets/), since the stored path starts with the live app's folder and Memos's path template may add
    subfolders. None if there is no such part or file, or it would leave the folder."""
    reference = reference or ""
    rest = reference[len("assets/"):] if reference.startswith("assets/") else reference.partition("/assets/")[2]
    parts = rest.split("/")
    if not rest or any(p in ("", ".", "..") for p in parts):
        return None
    path = os.path.join(data_dir, "assets", *parts)
    return path if os.path.isfile(path) else None


def photo_list(rows, data_dir):
    """The manifest's list of photos: ID, size and SHA-256 of each file, or nulls if the file is missing. ROWS
    are pg.photos(), read in the dump's own moment."""
    found = []
    for uid, reference in rows.items():
        path = _file(data_dir, reference)
        if path:
            found.append({"id": uid, "bytes": os.path.getsize(path), "sha256": pg.sha256(path)})
        else:
            found.append({"id": uid, "bytes": None, "sha256": None})
    return found


def check_files(db, data_dir, photos):
    """The photo_files check: every photo in the list is in DB and in DATA_DIR, with its size and SHA-256."""
    def result(status, detail, expected=None, actual=None):
        return {"id": "photo_files", "label": LABEL, "status": status, "detail": detail, "expected": expected,
                "actual": actual}
    if not (isinstance(photos, list) and all(isinstance(p, dict) and isinstance(p.get("id"), str) for p in photos)):
        return result("error", "the photo list could not be read")
    try:
        rows = pg.photos(lambda sql: pg.psql(pg.env(db, "memos"), sql))
    except (pg.PgError, ValueError, TypeError):
        return result("error", "the restored copy's photos could not be listed")
    missing = damaged = 0
    for p in photos:
        path = _file(data_dir, rows.get(p["id"]))
        if p.get("sha256") is None or not path:            # also an ID the database doesn't have
            missing += 1
        elif os.path.getsize(path) != p.get("bytes") or pg.sha256(path) != p["sha256"]:
            damaged += 1
    good = len(photos) - missing - damaged
    detail = f"{good} of {len(photos)} photo files are there and undamaged" + \
        (f"; {missing} missing" if missing else "") + (f"; {damaged} damaged" if damaged else "")
    return result("pass" if good == len(photos) else "fail", detail, len(photos), good)

