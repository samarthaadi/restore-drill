"""The verdict table of section 4, as code. Pure functions: no network. Code decides; the model only explains.

A night is a dict:
  interrupted   True if the drill stopped halfway
  box           ok, unavailable or signin
  last_proven   found, none or unreadable (the record of the last proven backup)
  arrival       finished, unfinished or none (since the latest 02:00)
  download      ok, transfer_failed, incomplete or checksum_differs
  bench         ok, wipe_not_proven or not_isolated
  checks        the attempt's checks, each {"id", "status"}
  photo_list    True if the backup has a list of photos (from slice 4)
  last_proven_fails_too   the last proven backup, tried again tonight, failed on the bench too (slice 3)
  replay_unfinished       the replay of a photo repair could not finish (slice 9)
A value that is missing or unknown means the drill didn't get that far: Not tested, never a pass.
"""
import datetime
import fractions
import math
import re
import zoneinfo

from common import settings

CHECK_ORDER = ("restores", "counts", "app_opens", "photo_files", "photos_open", "looks_like_last_proven")
# Checks whose slice is built. not_checked is allowed for the others
BUILT = {"restores", "counts", "app_opens", "photo_files", "looks_like_last_proven"}
PHOTO_CHECKS = {"photo_files", "photos_open"}
STAGES = {"box": ("ok", "unavailable", "signin"), "last_proven": ("found", "none", "unreadable"),
          "arrival": ("finished", "unfinished", "none"),
          "download": ("ok", "transfer_failed", "incomplete", "checksum_differs"),
          "bench": ("ok", "wipe_not_proven", "not_isolated")}
GOOD = {"box": ("ok",), "last_proven": ("found", "none"), "arrival": ("finished",), "download": ("ok",),
        "bench": ("ok",)}


def _allowed(check_id, n):
    """not_checked is allowed only here (section 4)."""
    return (check_id not in BUILT or (check_id in PHOTO_CHECKS and not n.get("photo_list"))
            or (check_id == "looks_like_last_proven" and n.get("last_proven") == "none"))


def _first_problem(n):
    """(id, status) of the first check, in the fixed order, that isn't a pass, or None. A check that is missing,
    unknown, given twice with different results, or not_checked where that isn't allowed, counts as error."""
    found = {}
    for c in n.get("checks") if isinstance(n.get("checks"), list) else []:
        if isinstance(c, dict) and c.get("id") in CHECK_ORDER:
            status = c.get("status")
            found[c["id"]] = status if found.get(c["id"], status) == status else "error"
    for check_id in CHECK_ORDER:
        status = found.get(check_id)
        if status == "not_checked" and _allowed(check_id, n):
            continue
        if status != "pass":
            return check_id, status if status == "fail" else "error"
    return None


def _view(n):
    """What the rows look at: each stage's value (None if unknown) and the first check problem."""
    stages = {name: n.get(name) if n.get(name) in values else None for name, values in STAGES.items()}
    known = n.get("interrupted") is False
    for name, value in stages.items():         # in order; stages after the first problem are never reached
        if value is None:
            known = False
        if value not in GOOD[name]:
            break
    reached = known and all(stages[name] in GOOD[name] for name in GOOD)
    return {"known": known, **stages, "first": _first_problem(n) if reached else None,
            "fails_too": n.get("last_proven_fails_too") is True, "replay_unfinished": n.get("replay_unfinished") is True}


def _before(v, stage):
    """True if the drill got past every stage before STAGE."""
    order = list(GOOD) + ["checks"]
    return v["known"] and all(v[s] in GOOD[s] for s in order[:order.index(stage)])


def _check(v, check_id, status="fail"):
    return _before(v, "checks") and v["first"] == (check_id, status)


# (verdict, reason, when). In the order of the table; decide() takes the first that applies.
ROWS = [
    ("not_tested", "interrupted", lambda v: not v["known"]),
    ("not_tested", "box_unavailable", lambda v: _before(v, "box") and v["box"] == "unavailable"),
    ("not_tested", "box_signin", lambda v: _before(v, "box") and v["box"] == "signin"),
    ("not_tested", "last_proven_unreadable", lambda v: _before(v, "last_proven") and v["last_proven"] == "unreadable"),
    ("no_backup", "unfinished_upload", lambda v: _before(v, "arrival") and v["arrival"] == "unfinished"),
    ("no_backup", "none_arrived", lambda v: _before(v, "arrival") and v["arrival"] == "none"),
    ("not_tested", "transfer_failed", lambda v: _before(v, "download") and v["download"] == "transfer_failed"),
    ("broken", "backup_incomplete", lambda v: _before(v, "download") and v["download"] == "incomplete"),
    ("broken", "checksum_differs", lambda v: _before(v, "download") and v["download"] == "checksum_differs"),
    ("not_tested", "wipe_not_proven", lambda v: _before(v, "bench") and v["bench"] == "wipe_not_proven"),
    ("not_tested", "bench_not_isolated", lambda v: _before(v, "bench") and v["bench"] == "not_isolated"),
    ("not_tested", "check_missing", lambda v: _before(v, "checks") and v["first"] is not None
     and v["first"][1] == "error"),
    ("not_tested", "bench_suspect", lambda v: _before(v, "checks") and v["fails_too"] and v["first"] is not None
     and v["first"] in {(c, "fail") for c in ("restores", "counts", "app_opens", "photo_files")}),
    ("broken", "restore_failed", lambda v: _check(v, "restores") and not v["fails_too"]),
    ("broken", "counts_differ", lambda v: _check(v, "counts") and not v["fails_too"]),
    ("broken", "app_did_not_open", lambda v: _check(v, "app_opens") and not v["fails_too"]),
    ("broken", "photo_files_missing", lambda v: _check(v, "photo_files") and not v["fails_too"]),
    ("not_tested", "replay_not_finished", lambda v: _check(v, "photos_open") and v["replay_unfinished"]),
    ("looks_wrong", "photos_do_not_open", lambda v: _check(v, "photos_open") and not v["replay_unfinished"]),
    ("looks_wrong", "looks_wrong", lambda v: _check(v, "looks_like_last_proven")),
    ("recoverable", "ok", lambda v: _before(v, "checks") and v["first"] is None),
]


def matching(night):
    """Every row that applies. Exactly one should."""
    v = _view(night)
    return [(verdict, reason) for verdict, reason, when in ROWS if when(v)]


def decide(night):
    """(verdict, reason) for one night: the first row that applies."""
    v = _view(night)
    return next((verdict, reason) for verdict, reason, when in ROWS if when(v))


def _at(day, clock, zone):
    """CLOCK ("05:00") on DAY in ZONE, in UTC."""
    hour, minute = (int(part) for part in clock.split(":"))
    return datetime.datetime.combine(day, datetime.time(hour, minute), zone).astimezone(datetime.timezone.utc)


def _zone(config):
    return zoneinfo.ZoneInfo(config.get("timezone") or "UTC")


DEFAULT_CLOCKS = {"backup_at": "02:00", "drill_at": "05:00"}


def due(now, clock="backup_at"):
    """The latest time at or before NOW when the backup should have run: backup_at in the configured zone. With
    clock="drill_at", when the drill should have started."""
    if now.utcoffset() is None:
        raise ValueError("a time without a time zone")
    config = settings.load_config()
    zone = _zone(config)
    day = now.astimezone(zone).date()
    for back in (0, 1):
        at = _at(day - datetime.timedelta(days=back), config.get(clock) or DEFAULT_CLOCKS[clock], zone)
        if at <= now:
            return at
    raise AssertionError("unreachable")


def next_run(now, done_tonight):
    """When the next scheduled drill starts: today's drill_at, then the second chance unless tonight already has
    a verdict, then tomorrow's drill_at. Days and hours are the configured zone's."""
    config = settings.load_config()
    zone = _zone(config)
    day, drill_at = now.astimezone(zone).date(), config.get("drill_at") or DEFAULT_CLOCKS["drill_at"]
    if now < _at(day, drill_at, zone):
        return _at(day, drill_at, zone)
    if not done_tonight and now < _at(day, settings.SECOND_CHANCE_AT, zone):
        return _at(day, settings.SECOND_CHANCE_AT, zone)
    return _at(day + datetime.timedelta(days=1), drill_at, zone)


def arrived(folders, now):
    """("finished", the newest finished backup since the latest 02:00), else ("unfinished", None) if there are
    folders since then but none has a manifest, else ("none", None). An older backup never hides a missed night."""
    since = due(now)
    tonight = [f for f in folders if settings.unstamp(f.backup_id) >= since]
    finished = sorted((f for f in tonight if f.finished), key=lambda f: f.backup_id)
    if finished:
        return "finished", finished[-1]
    return ("unfinished", None) if tonight else ("none", None)


FIRST_WORDS = {"recoverable": "Recoverable.", "looks_wrong": "Restores, but looks wrong.", "broken": "Broken.",
               "no_backup": "No backup arrived.", "not_tested": "Not tested."}
WORDS = {"interrupted": "The drill stopped before it finished.", "box_unavailable": "Box could not be reached.",
         "box_signin": "Box refused us. The owner needs to connect it again.",
         "last_proven_unreadable": "The record of the last good backup could not be read.",
         "unfinished_upload": "An upload started but did not finish.", "none_arrived": "",
         "transfer_failed": "The download did not match Box's own checksum, twice.",
         "backup_incomplete": "The backup is missing a part.", "checksum_differs": "The backup changed after it was made.",
         "wipe_not_proven": "The wipe of the test machine could not be proven.",
         "bench_not_isolated": "The test machine was not offline.", "check_missing": "A check gave no result.",
         "bench_suspect": "The last good backup failed too, so the test machine is the likelier fault.",
         "restore_failed": "The newest backup does not restore.", "counts_differ": "Rows are missing after the restore.",
         "app_did_not_open": "The app does not open or does not show its notes.",
         "photo_files_missing": "Photo files are missing or damaged.",
         "replay_not_finished": "The photo repair could not be tried again.",
         "photos_do_not_open": "The photos do not open.", "looks_wrong": "It does not look like the last good backup.",
         "ok": ""}


def headline(run):
    """The verdict in words, from fixed sentences only. It holds no loss, because the loss grows with time."""
    pair = (run.get("verdict"), run.get("reason"))
    if pair not in {(v, r) for v, r, _ in ROWS}:
        return "The last result could not be read."
    words = " ".join(w for w in (FIRST_WORDS[pair[0]], WORDS[pair[1]]) if w)
    if pair == ("recoverable", "ok") and _photos_open(run) != "pass":
        words += " Photos not opened."           # true until slice 9 opens them
    if pair[0] in ("broken", "no_backup", "looks_wrong") and not isinstance(run.get("approved"), dict):
        words += _walked(run.get("walk_back"))   # accepted, Restore uses this backup, not an older one
    return words


def _walked(walk):
    """The sentence about the older backups, or "" if the walk back can't be read."""
    if not isinstance(walk, dict):
        return ""
    if walk.get("result") == "found":
        at = _when(walk.get("taken_at"))
        return f" The newest one that works is from {at.day} {at:%b}, {at:%H:%M} UTC." if at else ""
    if walk.get("result") == "cut_short":
        return " We couldn't check older backups tonight."
    tried = walk.get("tried")
    if walk.get("result") == "none" and type(tried) is int and tried >= 0:
        return " No older backup we tried works." if tried else " There is no older backup."
    return ""


def _when(text):
    """The UTC time in TEXT (2027-01-01T02:00:03Z), or None if it isn't one."""
    try:
        return settings.unstamp(text.replace(":", "")) if isinstance(text, str) and TIME.match(text) else None
    except ValueError:
        return None


TIME = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")


def tonight(run):
    """The last attempt on the run's own backup, or {}: the older backups' tries are never tonight's."""
    attempts = run.get("attempts") if isinstance(run.get("attempts"), list) else []
    return next((a for a in reversed(attempts) if isinstance(a, dict) and a.get("backup_id") == run.get("backup_id")),
                {})


def _photos_open(run):
    checks = tonight(run).get("checks")
    found = [c.get("status") for c in checks if isinstance(c, dict) and c.get("id") == "photos_open"] \
        if isinstance(checks, list) else []
    return found[0] if found else None


# What an emptied app lost: the table, and its name in the findings.
EMPTIED = {"memo": "Notes and comments", "attachment": "Attachments", "user": "Accounts"}
NO_NOTES, NO_ADMIN = "There are no notes.", "There is no active admin."
# The tables whose rows and blank values are compared, and their names in the findings.
WATCHED = {**EMPTIED, "space": "Spaces"}
# Blank in ordinary use, so never a finding. memo.content has its own rule, which leaves out notes with a photo.
NORMALLY_BLANK = {"memo.space_id", "attachment.blob", "attachment.memo_id", "attachment.reference", "user.email",
                  "user.nickname", "user.avatar_url", "user.description", "space.description", "space.payload",
                  "memo.content"}
NAME = r"[a-z_][a-z0-9_]{0,62}"
ANOTHER = "(another name)"          # any other name isn't Memos's own, so it could be anything: the page is public
_NAME = rf"(?:{NAME}|{re.escape(ANOTHER)})"
_PERCENT, _COUNT = r"(?:\d|[1-9]\d|100)%", r"(?:0|[1-9]\d*)"
FINDING = re.compile("|".join([
    re.escape(NO_NOTES), re.escape(NO_ADMIN),
    rf"(?:{'|'.join(EMPTIED.values())}): [1-9]\d* in the last good backup, none now\.",
    rf"Note text: {_PERCENT} blank before, {_PERCENT} now\.",
    rf"(?:{'|'.join(WATCHED.values())}): {_COUNT} in the last good backup, {_COUNT} now\.",
    rf"(?:{'|'.join(WATCHED.values())}): {_COUNT} now, down from a high of [1-9]\d*\.",
    rf"Blank values in (?:{'|'.join(WATCHED)})\.{_NAME}: {_PERCENT} before, {_PERCENT} now\.",
    rf"Table {_NAME} is missing\.", rf"Column {_NAME}\.{_NAME} (?:is missing|has another type)\.",
    r"New tables: [1-9]\d*\.", rf"New columns in {_NAME}: [1-9]\d*\."]))


def emptied(old, new):
    """What says the app was emptied: NEW (tables and facts) has no notes or no active admin, or memo, attachment
    or user had rows in OLD, the last proven backup (None if there is none yet), and has none now."""
    found = [words for fact, words in (("notes", NO_NOTES), ("active_admins", NO_ADMIN)) if new["facts"][fact] == 0]
    for table, name in EMPTIED.items() if old else ():
        before = old["tables"].get(table, {}).get("rows")
        if before and not new["tables"].get(table, {}).get("rows"):
            found.append(f"{name}: {before} in the last good backup, none now.")
    return found


def _whole(value):
    return type(value) is int and value >= 0


def comparable(side):
    """True if SIDE (tables and facts) has every part compare() reads, each in its shape. What can't be compared
    is an error, never a pass."""
    facts, tables = side.get("facts"), side.get("tables")
    return (isinstance(facts, dict) and all(_whole(facts.get(k)) for k in ("notes", "active_admins", "empty_notes"))
            and facts["empty_notes"] <= facts["notes"] and isinstance(tables, dict)
            and all(isinstance(t, dict) and _whole(t.get("rows")) and isinstance(t.get("columns"), dict)
                    and all(isinstance(c, dict) and isinstance(c.get("type"), str) and _whole(c.get("blank"))
                            and c["blank"] <= t["rows"] for c in t["columns"].values())
                    for t in tables.values()))


def _name(name):
    return name if re.fullmatch(NAME, name) else ANOTHER


def _percent(part, whole):
    """PART of WHOLE in percent, exactly; 0 for a table with no rows."""
    return fractions.Fraction(100 * part, whole) if whole else fractions.Fraction(0)


def _rounded(percent):
    """PERCENT as a whole number, half up."""
    return math.floor(percent + fractions.Fraction(1, 2))


def raise_high_water(old, new):
    """For each table in WATCHED: the highest of OLD's high water, OLD's own rows and NEW's rows. OLD, the last
    proven record, may be None or have no high water. A table that is missing counts as not there."""
    counts = [(old or {}).get("high_water") or {}]
    counts += [{t: side["tables"][t]["rows"] for t in WATCHED if t in side["tables"]} for side in (old, new) if side]
    return {t: max(c[t] for c in counts if t in c) for t in WATCHED if any(t in c for c in counts)}


def compare(old, new):
    """Everything emptied() says, then what else shows that NEW, a restored copy, isn't like OLD, the last proven
    backup: note text, rows (also a fall from OLD's high water, which catches a slow loss), blank values, then
    tables and columns, each in name order. Both must be comparable(). Nothing is said twice, and only names from
    OLD are said."""
    found = emptied(old, new)
    if not old:
        return found
    before, now = old["tables"], new["tables"]
    a, b = old["facts"], new["facts"]
    was, share = (_percent(f["empty_notes"], f["notes"]) for f in (a, b))
    if b["empty_notes"] - a["empty_notes"] > settings.EMPTY_NOTES and share - was > settings.EMPTY_NOTES_PERCENT:
        found.append(f"Note text: {_rounded(was)}% blank before, {_rounded(share)}% now.")
    watched = [t for t in sorted(WATCHED) if t in before and t in now]
    high = old.get("high_water") or {}                       # none: each table's own rows
    for table in watched:
        a, b = before[table]["rows"], now[table]["rows"]
        if table in EMPTIED and a and not b:
            continue                                         # emptied() said it
        fell, grew, top = a - b, b - a, high.get(table, a)
        if (fell > settings.FALL_ROWS and fell * 100 > settings.FALL_PERCENT * a
                or grew > settings.GROW_ROWS and grew * 100 > settings.GROW_PERCENT * a):
            found.append(f"{WATCHED[table]}: {a} in the last good backup, {b} now.")
        elif top - b > settings.FALL_ROWS and (top - b) * 100 > settings.FALL_PERCENT * top:    # only falls
            found.append(f"{WATCHED[table]}: {b} now, down from a high of {top}.")
    for table in watched:
        a, b = before[table], now[table]
        for column in sorted(a["columns"]):
            old_column, new_column = a["columns"][column], b["columns"].get(column)
            if f"{table}.{column}" in NORMALLY_BLANK or not new_column or new_column["type"] != old_column["type"]:
                continue
            x, y = old_column["blank"], new_column["blank"]
            was, share = _percent(x, a["rows"]), _percent(y, b["rows"])
            if share - was > settings.BLANK_POINTS and y - x >= settings.BLANK_ROWS:
                found.append(f"Blank values in {table}.{_name(column)}: {_rounded(was)}% before, {_rounded(share)}% now.")
    found += [f"Table {_name(t)} is missing." for t in sorted(before) if t not in now]
    if set(now) - set(before):
        found.append(f"New tables: {len(set(now) - set(before))}.")
    for table in sorted(set(before) & set(now)):
        a, b = before[table]["columns"], now[table]["columns"]
        for column in sorted(a):
            if column not in b:
                found.append(f"Column {_name(table)}.{_name(column)} is missing.")
            elif b[column]["type"] != a[column]["type"]:
                found.append(f"Column {_name(table)}.{_name(column)} has another type.")
        if set(b) - set(a):
            found.append(f"New columns in {_name(table)}: {len(set(b) - set(a))}.")
    return found


def finding(text):
    """True only for a sentence that compare() makes."""
    return isinstance(text, str) and FINDING.fullmatch(text) is not None


def loss_hours(taken_at, at):
    """What would be lost if the app broke at AT: the hours since TAKEN_AT, rounded up; 0 for less than an hour."""
    if not isinstance(taken_at, str):
        raise ValueError(f"not a time: {taken_at!r}")
    taken = datetime.datetime.strptime(taken_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)
    seconds = (at - taken).total_seconds()
    return 0 if seconds < 3600 else math.ceil(seconds / 3600)


def loss_text(taken_at, now):
    """What would be lost if the app broke NOW: since TAKEN_AT, rounded up to whole hours."""
    hours = loss_hours(taken_at, now)
    if not hours:
        return "If the app broke now, you'd lose less than an hour."
    return f"If the app broke now, you'd lose at most {hours} hour{'s' if hours != 1 else ''}."
