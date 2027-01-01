"""Postgres through its own tools (psql, pg_dump, pg_restore), so no database driver is needed."""
import hashlib
import json
import os
import re
import secrets
import subprocess
import tempfile
import threading

from common import settings


class PgError(Exception):
    """A Postgres tool failed. The message is scrubbed of row data."""

    def __init__(self, message):
        super().__init__(scrub(message))


class PgTimeout(PgError):
    """A Postgres tool took longer than PG_TIMEOUT_S: the drill's fault, never the backup's."""


DATA_LINE = re.compile(r"^(?:[\w:<>/. -]*: )?(?:CONTEXT|DETAIL):")      # also after "pg_restore: " or "psql:x:3: "
# A row value quoted in an error: after the message's colon (invalid input syntax, malformed array literal,
# date/time field value out of range, ...), or in 'value "..." is out of range'. Identifiers such as
# role "memos" or table "memo" are quoted too, but never after ': ' or 'value '.
# A value can hold quotes and go on over several lines, so its end can't be found: everything from its opening
# quote to the end of the line goes, and so do the lines after it, up to the next message.
VALUE = re.compile(r'(: |\bvalue )".*')
RANGE = re.compile(r'" is out of range for type (integer|smallint|bigint|numeric|real|double precision)$')
# The start of a new message. Lines after a data line belong to it until one of these comes.
MESSAGE = re.compile(r"^(?:(?:pg_restore|pg_dump|psql)\S*: |(?:ERROR|WARNING|FATAL|PANIC|NOTICE|HINT|INFO|LOG"
                     r"|STATEMENT|error|warning|fatal): )")


def scrub(text):
    """Text from Postgres without row data: no CONTEXT or DETAIL lines, no COPY data lines (they hold a tab), no
    row value quoted in an error, and none of the lines that continue them, up to the next message."""
    kept, dropping = [], False
    for line in text.splitlines():
        if DATA_LINE.match(line) or "\t" in line:
            dropping = True
        elif not dropping or MESSAGE.match(line):
            value, out_of_range = VALUE.search(line), RANGE.search(line)
            dropping = bool(value)
            if value:
                line = line[:value.end(1)] + "(value removed)" + (
                    f" is out of range for type {out_of_range[1]}" if out_of_range else "")
            kept.append(line)
    return "\n".join(kept)


def tool(name):
    return os.path.join(settings.PG_BIN, name)


def env(db, user):
    """The environment for a Postgres tool that works in DB as USER. PGHOST and PGPORT pass through."""
    return {**os.environ, "PGDATABASE": db, "PGUSER": user, "PGCONNECT_TIMEOUT": "10"}


def psql(env, sql, **variables):
    """psql's output for SQL sent on standard input, where :'name' and :"name" work (with -c they don't)."""
    command = [tool("psql"), "-X", "-q", "-At", "-w", "-v", "ON_ERROR_STOP=1"]
    for name, value in variables.items():
        command += ["-v", f"{name}={value}"]
    out = _run(command, env, sql)
    return out[:-1] if out.endswith("\n") else out


class Snapshot:
    """One psql session holding one exported snapshot open: pg_dump and the counts see the same moment."""

    def __init__(self, env):
        self.env = env

    def __enter__(self):
        self._errors = tempfile.TemporaryFile("w+")
        self.proc = subprocess.Popen([tool("psql"), "-X", "-q", "-At", "-w", "-v", "ON_ERROR_STOP=1"], env=self.env,
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self._errors, text=True)
        try:
            self.name = self.ask("BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY;"
                                 " SELECT pg_export_snapshot();")
        except BaseException:
            self.__exit__()
            raise
        return self

    def ask(self, sql):
        """The session's output for SQL, like psql()."""
        marker = "--end-" + secrets.token_hex(8)
        watchdog = threading.Timer(settings.PG_TIMEOUT_S, self.proc.kill)     # so a hung session can't hang us
        watchdog.start()
        try:
            self.proc.stdin.write(f"{sql}\n\\echo {marker}\n")
            self.proc.stdin.flush()
            lines = []
            for line in self.proc.stdout:
                if line == marker + "\n":
                    return "".join(lines)[:-1]
                lines.append(line)
        except BrokenPipeError:
            pass
        finally:
            watchdog.cancel()
        self.proc.wait()
        self._errors.seek(0)
        raise PgError(self._errors.read().strip() or "the snapshot session ended")

    def __exit__(self, *exc):
        try:
            self.proc.stdin.close()            # psql ends, and the transaction with it
        except BrokenPipeError:
            pass
        try:
            self.proc.wait(10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        self.proc.stdout.close()
        self._errors.close()


def _run(command, env, stdin=None):
    try:
        done = subprocess.run(command, input=stdin, env=env, capture_output=True, text=True,
                              timeout=settings.PG_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        raise PgTimeout(f"{os.path.basename(command[0])} took longer than {settings.PG_TIMEOUT_S:g} s")
    except OSError as e:
        raise PgError(f"{os.path.basename(command[0])} could not be run: {e}")
    if done.returncode:
        raise PgError(done.stderr.strip())
    return done.stdout


def ready():
    """True if Postgres answers."""
    # pg_isready's own limit (3 s unless -t) must end before ours, or a slow answer is a crash, not a no
    seconds = max(1, int(settings.COMMAND_TIMEOUT_S) - 1)
    try:
        return subprocess.run([tool("pg_isready"), "-q", "-t", str(seconds)], env=os.environ,
                              timeout=settings.COMMAND_TIMEOUT_S, capture_output=True).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def snapshot_dump(env, path):
    """Dumps the database to PATH, and counts it and lists its photos, from one moment. The time is the
    database's own."""
    with Snapshot(env) as snapshot:
        _run([tool("pg_dump"), "-Fc", "--no-password", "--lock-wait-timeout=60s", f"--snapshot={snapshot.name}",
              "-f", path], env)
        ask = snapshot.ask
        taken_at = ask("""SELECT to_char(now() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"');""")
        return {"taken_at": taken_at, "server_version": ask("SHOW server_version;").split()[0],
                "tables": profile(ask), "facts": facts(ask, taken_at), "photos": photos(ask)}


def ident(name):
    """A table or column name, quoted for SQL whatever is in it."""
    return '"' + name.replace('"', '""') + '"'


TABLES_SQL = """
SELECT coalesce(json_agg(json_build_array(t.table_name,
         (SELECT coalesce(json_agg(json_build_array(c.column_name, c.data_type) ORDER BY c.ordinal_position), '[]')
            FROM information_schema.columns c WHERE c.table_schema = 'public' AND c.table_name = t.table_name))
         ORDER BY t.table_name), '[]')
  FROM information_schema.tables t WHERE t.table_schema = 'public' AND t.table_type = 'BASE TABLE';
"""


def _blank(column, kind):
    """When a value counts as blank: null; for text also only spaces; for JSON also null, {} or []; for bytes empty."""
    c = ident(column)
    if kind in ("text", "character varying", "character"):
        return f"{c} IS NULL OR btrim({c}) = ''"
    if kind in ("json", "jsonb"):
        return f"{c} IS NULL OR {c}::jsonb IN ('null', '{{}}', '[]')"
    if kind == "bytea":
        return f"{c} IS NULL OR length({c}) = 0"
    return f"{c} IS NULL"


def profile(ask):
    """Rows, and blank values per column, of every table. ASK runs SQL and gives psql's output."""
    tables = json.loads(ask(TABLES_SQL))
    if not tables:
        return {}
    counts = " UNION ALL ".join(
        f"SELECT {i}, ARRAY[count(*){''.join(f', count(*) FILTER (WHERE {_blank(c, kind)})' for c, kind in columns)}]"
        f" FROM public.{ident(table)}" for i, (table, columns) in enumerate(tables))
    found = {}
    for line in ask(counts + ";").splitlines():
        i, numbers = line.split("|")
        found[int(i)] = [int(n) for n in numbers.strip("{}").split(",")]
    return {table: {"rows": found[i][0],
                    "columns": {c: {"type": kind, "blank": n} for (c, kind), n in zip(columns, found[i][1:])}}
            for i, (table, columns) in enumerate(tables)}


# What the app holds, in Memos's own terms. A comment is a memo plus a COMMENT relation. Times are Unix seconds
# that a user can set, so ones after the moment of the backup are ignored. Not now(): Memos rounds a new note's
# time up, so a note made just before the backup would count in a restored copy but not in the backup.
FACTS_SQL = """
WITH note AS (SELECT * FROM memo m WHERE NOT EXISTS
               (SELECT 1 FROM memo_relation r WHERE r.memo_id = m.id AND r.type = 'COMMENT'))
SELECT json_build_object(
  'notes', (SELECT count(*) FROM note),
  'photos', (SELECT count(*) FROM attachment WHERE type LIKE 'image/%'),
  'empty_notes', (SELECT count(*) FROM note n WHERE btrim(n.content) = ''
                    AND NOT EXISTS (SELECT 1 FROM attachment a WHERE a.memo_id = n.id)),
  'active_admins', (SELECT count(*) FROM "user" WHERE role = 'ADMIN' AND row_status = 'NORMAL'),
  'newest_note_at', (SELECT to_char(to_timestamp(max(created_ts)) AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"')
                       FROM note WHERE created_ts <= extract(epoch FROM timestamptz '{at}')));
"""


def facts(ask, at):
    """AT is the backup's taken_at, 2027-01-01T02:00:03Z."""
    if not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", str(at)):
        raise ValueError(f"not a time: {at!r}")
    return json.loads(ask(FACTS_SQL.format(at=at)))


# Photos whose bytes Memos keeps in the database (measured on 26.11.3: storage_type '', reference '', the bytes
# in blob) are in the dump and have no file, so they are left out. Photos kept elsewhere (S3) stay: no copy of
# them is in the backup.
PHOTOS_SQL = """SELECT coalesce(json_agg(json_build_array(uid, reference) ORDER BY uid), '[]')
  FROM attachment WHERE type LIKE 'image/%' AND blob IS NULL;"""


def photos(ask):
    """{attachment.uid: reference} of every photo that should have a file."""
    return dict(json.loads(ask(PHOTOS_SQL)))


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def create_db(name):
    """A new, empty database owned by memos."""
    psql(env("postgres", "postgres"), "CREATE DATABASE :\"name\" OWNER memos TEMPLATE template0 ENCODING 'UTF8';",
         name=name)


def list_exit(path):
    """The exit code of pg_restore --list: the quick look most people rely on. It reads the table of contents only."""
    return _exit([tool("pg_restore"), "--list", path])


def read_exit(path):
    """The exit code of pg_restore reading the whole dump to nowhere: no database is needed or made."""
    return _exit([tool("pg_restore"), "--exit-on-error", "-f", os.devnull, path])


def _exit(command):
    try:
        return subprocess.run(command, env=os.environ, capture_output=True, timeout=settings.PG_TIMEOUT_S).returncode
    except subprocess.TimeoutExpired:
        raise PgTimeout(f"{os.path.basename(command[0])} took longer than {settings.PG_TIMEOUT_S:g} s")
    except OSError as e:
        raise PgError(f"{os.path.basename(command[0])} could not be run: {e}")


def restore(db, path):
    """Restores the dump into DB, never as the superuser (a dump can hold code), and never with --create (it
    takes the name in the dump, which would be the live one)."""
    _run([tool("pg_restore"), "--exit-on-error", "--no-owner", "--no-acl", "--no-password", "-U", "memos", "-d", db,
          path], env(db, "memos"))
