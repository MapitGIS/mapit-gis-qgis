"""The copies on this computer: their names, their record, read-only marking, recovery.

The record is SQLite in the profile folder (mapit_gis/copies.sqlite, plan 9.5):
one row per copy the plugin kept. It is what decides whether a file may ever
sync (plan rule 2): a file with no working-copy record in this profile is a view
copy, whatever the file says. Phase 1 records only view copies.

Names (plan 7.4): the title is chosen by whichever member uploaded the project,
so it is never trusted as a path. A copy is `<name> (view, <id>).gpkg`, where
<name> keeps letters, digits, spaces, "-" and "_", drops leading dots, avoids
Windows' reserved names and is cut to 60 characters, and <id> is the first eight
characters of the project id. An existing file is never replaced: the next free
numbered name is taken instead.
"""

import json
import os
import re
import sqlite3
import stat
import time
from dataclasses import dataclass
from pathlib import Path

from .sync import client as _engine

VIEW = "view"
NAME_LIMIT = 60
_RESERVED = {"con", "prn", "aux", "nul", *(f"com{n}" for n in range(1, 10)), *(f"lpt{n}" for n in range(1, 10))}
# The names this plugin writes, and only those, are what recovery may touch.
COPY_NAME = re.compile(r".+ \(view, [0-9a-f]{8}\)( [0-9]+)?\.gpkg")
PART_SUFFIX = ".part"


def safe_name(title):
    kept = "".join(c if c.isalnum() or c in "-_" else " " if c.isspace() else "" for c in (title or ""))
    kept = " ".join(kept.split()).lstrip(".").strip()[:NAME_LIMIT].strip()
    if not kept or kept.lower().split(".")[0] in _RESERVED:
        kept = f"Project {kept}".strip() if kept else "Project"
    return kept


def file_name(title, project_id, number=1):
    base = f"{safe_name(title)} (view, {project_id[:8].lower()})"
    return f"{base}.gpkg" if number == 1 else f"{base} {number}.gpkg"


def free_path(folder, title, project_id):
    """The first name for this copy that neither a file nor a download in progress uses."""
    for number in range(1, 1000):
        path = os.path.join(folder, file_name(title, project_id, number))
        if not os.path.lexists(path) and not os.path.lexists(path + PART_SUFFIX):
            return path
    raise FileExistsError(f"no free name for {project_id} in {folder}")


def create_part(path):
    """Create path + ".part" new and exclusively, never following a link; an open binary file."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(path + PART_SUFFIX, flags, 0o600)
    return os.fdopen(fd, "wb")


def rename_no_replace(source, target):
    """Rename source to target, failing if target exists: never replaces a file."""
    if os.name == "nt":
        os.rename(source, target)  # Windows refuses to replace an existing file
        return
    try:
        os.link(source, target)  # fails if target exists, atomically
    except FileExistsError:
        raise
    except OSError:
        # A file system without hard links (FAT, some network shares): check, then rename.
        if os.path.lexists(target):
            raise FileExistsError(target) from None
        os.rename(source, target)
        return
    os.unlink(source)


def mark_read_only(path):
    """POSIX permissions on macOS and Linux; the read-only attribute on Windows (S6).

    Readable by its owner alone: a copy can hold the project's service credentials.
    """
    os.chmod(path, stat.S_IRUSR)


def is_read_only(path):
    return not os.access(path, os.W_OK) or not (os.stat(path).st_mode & stat.S_IWUSR)


@dataclass(frozen=True)
class Copy:
    path: str
    host_set: str
    project_id: str
    org_id: str
    kind: str
    head_version: int | None
    schema_hash: str | None
    size: int
    mtime: float
    changelog_seq: int
    title: str
    kept_at: float


class Copies:
    """The record. Opened and used on the main thread only."""

    def __init__(self, path):
        self.path = path
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self._db = sqlite3.connect(path)
        self._db.execute(
            """CREATE TABLE IF NOT EXISTS copies (
                path TEXT PRIMARY KEY,
                host_set TEXT NOT NULL,
                project_id TEXT NOT NULL,
                org_id TEXT NOT NULL,
                kind TEXT NOT NULL CHECK (kind IN ('view')),
                head_version INTEGER,
                schema_hash TEXT,
                size INTEGER NOT NULL,
                mtime REAL NOT NULL,
                changelog_seq INTEGER NOT NULL,
                title TEXT NOT NULL,
                kept_at REAL NOT NULL
            )"""
        )
        self._db.commit()

    def close(self):
        self._db.close()

    def record(self, copy):
        with self._db:
            self._db.execute(
                "INSERT INTO copies VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (copy.path, copy.host_set, copy.project_id, copy.org_id, copy.kind, copy.head_version,
                 copy.schema_hash, copy.size, copy.mtime, copy.changelog_seq, copy.title, copy.kept_at),
            )

    def update(self, path, head_version, schema_hash, size, mtime, changelog_seq):
        """After a pull: the version the file now holds, and the file as it is (A1)."""
        with self._db:
            self._db.execute(
                "UPDATE copies SET head_version = ?, schema_hash = ?, size = ?, mtime = ?, changelog_seq = ? "
                "WHERE path = ?",
                (head_version, schema_hash, size, mtime, changelog_seq, path),
            )

    def drop(self, path):
        with self._db:
            self._db.execute("DELETE FROM copies WHERE path = ?", (path,))

    def _rows(self, query, args=()):
        return [Copy(*row) for row in self._db.execute(query, args).fetchall()]

    def all(self, host_set=None):
        if host_set:
            return self._rows("SELECT * FROM copies WHERE host_set = ? ORDER BY kept_at", (host_set,))
        return self._rows("SELECT * FROM copies ORDER BY kept_at")

    def for_project(self, host_set, project_id):
        """This project's copies here, oldest first; the last is the newest."""
        return self._rows(
            "SELECT * FROM copies WHERE host_set = ? AND project_id = ? ORDER BY kept_at", (host_set, project_id)
        )

    def by_path(self, path):
        found = self._rows("SELECT * FROM copies WHERE path = ?", (path,))
        return found[0] if found else None


def describe_file(path):
    """(size, mtime) of a file as it is now."""
    info = os.stat(path)
    return info.st_size, info.st_mtime


def new_copy(path, host_set, project_id, org_id, head_version, schema_hash, changelog_seq, title):
    size, mtime = describe_file(path)
    return Copy(path, host_set, project_id, org_id, VIEW, head_version, schema_hash, size, mtime,
                changelog_seq, title, time.time())


# --- what is inside a file ------------------------------------------------------------------------

NOT_A_PROJECT = "not_a_project"  # no release lock: not a copy the service made
WRONG_PROJECT = "wrong_project"  # the lock names another project or organisation
DAMAGED = "damaged"  # not a readable SQLite file, or quick_check failed
INTERNAL_PREFIXES = ("mapit_", "mapitgis_")  # the sync extension's and the apps' own tables (C8)


@dataclass(frozen=True)
class Inspection:
    problem: str | None  # None: a sound copy of a Mapit GIS Cloud project
    project_id: str | None = None
    org_id: str | None = None
    schema_hash: str | None = None
    layers: tuple = ()
    changelog_seq: int = 0


def inspect(path, project_id=None, org_id=None):
    """Read a copy without writing to it: its release lock, its health, its layers.

    Opened read-only through SQLite's URI, so nothing is created beside it. Slow on a
    large file (quick_check reads it all), so it runs in a task (review, performance 1).
    """
    try:
        db = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
    except sqlite3.Error:
        return Inspection(DAMAGED)
    try:
        try:
            lock = db.execute('SELECT "project_id", "org_id", "schema_hash" FROM "mapit_project" WHERE "id" = 1').fetchone()
        except sqlite3.DatabaseError as error:
            return Inspection(NOT_A_PROJECT if "no such table" in str(error) else DAMAGED)
        if lock is None:
            return Inspection(NOT_A_PROJECT)
        found_project, found_org, schema_hash = lock
        if (project_id and found_project != project_id) or (org_id and found_org != org_id):
            return Inspection(WRONG_PROJECT, found_project, found_org)
        check = db.execute("PRAGMA quick_check").fetchall()
        if [row[0] for row in check] != ["ok"]:
            return Inspection(DAMAGED, found_project, found_org)
        tables = db.execute(
            "SELECT \"table_name\" FROM \"gpkg_contents\" WHERE \"data_type\" = 'features' ORDER BY \"table_name\""
        ).fetchall()
        layers = tuple(t for (t,) in tables if not t.lower().startswith(INTERNAL_PREFIXES))
        try:
            (seq,) = db.execute('SELECT COALESCE(MAX("seq"), 0) FROM "mapit_changelog"').fetchone()
        except sqlite3.OperationalError:
            seq = 0
        return Inspection(None, found_project, found_org, schema_hash, layers, int(seq))
    except sqlite3.DatabaseError:
        return Inspection(DAMAGED)
    finally:
        db.close()


def layer_names(path):
    """The layers inspect() would add, read cheaply, for Open."""
    try:
        db = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
    except sqlite3.Error:
        return ()
    try:
        tables = db.execute(
            "SELECT \"table_name\" FROM \"gpkg_contents\" WHERE \"data_type\" = 'features' ORDER BY \"table_name\""
        ).fetchall()
        return tuple(t for (t,) in tables if not t.lower().startswith(INTERNAL_PREFIXES))
    except sqlite3.DatabaseError:
        return ()
    finally:
        db.close()


# --- the check (phase 3, docs/phase-3.md D5 to D11) ---------------------------------------------
#
# What damage a copy carries, read only and in about a millisecond. The pinned engine's own
# verify (checks 1 and 6 of gpkg-write-behaviour.md 7.3) comes first; the rest is what QGIS and
# GDAL can do to a file that the engine does not look for. A view copy is never repaired here:
# any damage is answered with Download again (D2).

MISSING = "missing"  # an object the extension installs is missing or its text differs (engine)
IDENTITY_LOST = "identity_lost"  # a tracked table has no uuid column (engine)
UNEXPECTED = "unexpected"  # a mapit_* trigger or index the extension would not put there
CHANGELOG_COLUMN = "changelog_column"  # a column of mapit_changelog or mapit_changelog_state is gone
NO_UNIQUE_INDEX = "no_unique_index"  # a table declares UNIQUE with no index behind it: writes fail
BULK_LOAD = "bulk_load"  # an import stopped part way (bulk_load_of is set)
UNREADABLE = "unreadable"  # not a file SQLite can read as a Mapit project

_expected_columns = None


def _changelog_columns():
    """The columns the two changelog tables must have, from the engine's own statements (D8):
    their CREATE TABLE in INSTALL, then each UPGRADE column the table lacks, as the engine's
    install_extension does. Derived, not listed, so it follows the pinned engine through any
    extension version; built once, in a scratch database that never touches a copy."""
    global _expected_columns
    if _expected_columns is None:
        tables = ("mapit_changelog", "mapit_changelog_state")
        scratch = sqlite3.connect(":memory:")
        try:
            for statement in _engine.SQL.install:
                if re.match(r'CREATE TABLE IF NOT EXISTS "(mapit_changelog|mapit_changelog_state)" ', statement):
                    scratch.execute(statement)
            for table, column, statement in _engine.SQL.upgrade:
                if not _engine.has_column(scratch, table, column):
                    scratch.execute(statement)
            _expected_columns = {
                t: {r[0].lower() for r in scratch.execute("SELECT name FROM pragma_table_info(?)", (t,))} for t in tables
            }
        finally:
            scratch.close()
    return _expected_columns


def _expected_names(tables):
    """Per table, the names of the mapit_* triggers and indexes the extension installs on it:
    the same objects the engine's verify_extension compares, by name only."""
    gen, sql = _engine.gen, _engine.SQL
    names = {t.name: set() for t in tables.values()}
    for t in tables.values():
        names[t.name] |= {gen.render_name(n, t.name, t.pk) for _, n, _ in gen.expected_from_install(sql.tracked["install"])}
    for child in sql.roles["child"]:
        ct = tables.get(child["table"])
        if ct is None:
            continue
        v = gen.child_vars(child, ct.pk)
        names[ct.name] |= {gen.render_name_vars(n, v) for _, n, _ in gen.expected_from_install(sql.child["child_install"])}
        for parent in tables.values():
            if sql.role_of(parent.name) == "collected":
                pv = gen.child_vars(child, ct.pk, parent.name, parent.pk)
                names[ct.name] |= {gen.render_name_vars(n, pv) for _, n, _ in gen.expected_from_install(sql.child["child_link"])}
    return names


def _missing_unique_indexes(db):
    """Tables whose stored CREATE TABLE declares a UNIQUE constraint SQLite has no index for: the
    file GDAL's AlterFieldDefn leaves "malformed" (gpkg-write-behaviour.md 2.4). The stored text is
    replayed in a scratch in-memory database, so SQLite itself says which constraint indexes it
    needs (D9); each must then exist in the copy's sqlite_master. PRAGMA index_list cannot answer:
    it lists the index the definition implies, present or not. Only an ordinary CREATE TABLE is
    replayed, one statement (execute refuses a second), into a database that is then discarded."""
    damaged = []
    stored = {name for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
    for name, text in db.execute("SELECT name, sql FROM sqlite_master WHERE type = 'table' AND sql IS NOT NULL "
                                 "AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\' ORDER BY name").fetchall():
        if not text.upper().startswith("CREATE TABLE"):
            continue  # CREATE VIRTUAL TABLE (GDAL's R-tree) declares no constraint index
        scratch = sqlite3.connect(":memory:")
        try:
            scratch.execute(text)
            needed = {r[1] for r in scratch.execute("SELECT * FROM pragma_index_list(?)", (name,)) if r[3] == "u"}
        except sqlite3.Error:
            needed = None  # a definition SQLite cannot read again is damage too
        finally:
            scratch.close()
        if needed is None or needed - stored:
            damaged.append(name)
    return damaged


def check(db):
    """The damage a Mapit copy carries, as (kind, name) pairs; () when it is sound.

    Read only, on an open connection (the pull's own, or check_file's). Checks, from
    gpkg-write-behaviour.md 7.3: 1 and 6 the engine's verify_extension (missing or changed
    objects, a lost uuid column); 2 and 3 a mapit_* trigger or index on a tracked table that the
    extension would not install there, which is also how a link trigger whose parent layer was
    deleted, or a renamed layer's old triggers, show; 4 the changelog tables' columns; 5 a UNIQUE
    with no index; and bulk_load_of. A file SQLite cannot read as a project is UNREADABLE.
    """
    try:
        found = []
        report = _engine.verify_extension(db)
        found += [(IDENTITY_LOST, t) for t in report["identity_lost"]]
        found += [(MISSING, n) for n in report["missing"]]
        tables = _engine.feature_tables(db)
        expected = _expected_names(tables)
        for table, names in expected.items():
            present = db.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('trigger', 'index') AND tbl_name = ? "
                "AND name LIKE 'mapit\\_%' ESCAPE '\\' ORDER BY name", (table,)).fetchall()
            found += [(UNEXPECTED, n) for (n,) in present if n not in names]
        for table, columns in _changelog_columns().items():
            have = {r[0].lower() for r in db.execute("SELECT name FROM pragma_table_info(?)", (table,))}
            if have:  # a missing table is the engine's MISSING (its index went with it)
                found += [(CHANGELOG_COLUMN, f"{table}.{c}") for c in sorted(columns - have)]
        found += [(NO_UNIQUE_INDEX, t) for t in _missing_unique_indexes(db)]
        try:
            row = db.execute('SELECT "bulk_load_of" FROM "mapit_changelog_state" WHERE "id" = 1').fetchone()
        except sqlite3.OperationalError:
            row = None  # no table or no column: reported above
        if row is not None and row[0] is not None:
            found.append((BULK_LOAD, row[0]))
        return tuple(found)
    except sqlite3.Error:
        return ((UNREADABLE, ""),)


def check_file(path):
    """check() on the file at path, opened read only: nothing is created beside it."""
    try:
        db = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
    except sqlite3.Error:
        return ((UNREADABLE, ""),)
    try:
        return check(db)
    finally:
        db.close()


def _spelling(name):
    """A column name compared as the apps compare it: without case, and either dialect
    (tableName or table_name, layerInfoJson or layer_info_json)."""
    return name.lower().replace("_", "")


def retired_layers(path):
    """The layers a release retired (structure-editor-plan.md, contract 4): "retired": true in
    the layer's settings JSON. Read leniently, as the apps read it: a file without the table,
    a column under another name or settings that are not JSON retire nothing."""
    try:
        db = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
    except sqlite3.Error:
        return frozenset()
    try:
        cursor = db.execute('SELECT * FROM "mapitgis_layers_info"')
        columns = {_spelling(d[0]): i for i, d in enumerate(cursor.description)}
        table, settings = columns.get("tablename"), columns.get("layerinfojson")
        if table is None or settings is None:
            return frozenset()
        retired = set()
        for row in cursor:
            name, raw = row[table], row[settings]
            try:
                info = json.loads(raw) if isinstance(raw, str) else None
            except ValueError:
                continue
            if isinstance(name, str) and isinstance(info, dict) and info.get("retired") is True:
                retired.add(name)
        return frozenset(retired)
    except sqlite3.DatabaseError:
        return frozenset()
    finally:
        db.close()


def has_local_changes(copy):
    """Edited since it was kept (C7, A1): its changelog grew, or its size or time moved while
    its watermark did not. A pull moves the watermark and writes with logging off; an edit
    never moves the watermark, so a moved file whose watermark is ahead of the record was
    pulled into (and recovery brings the record up to it)."""
    if not os.path.exists(copy.path):
        return False
    if changelog_seq(copy.path) > copy.changelog_seq:
        return True
    if describe_file(copy.path) == (copy.size, copy.mtime):
        return False
    held = watermark(copy.path)
    return held is None or copy.head_version is None or held <= copy.head_version


def watermark(path):
    """The pull watermark the file holds (mapit_changelog_state), or None when it cannot be read."""
    try:
        db = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
    except sqlite3.Error:
        return None
    try:
        row = db.execute('SELECT "watermark" FROM "mapit_changelog_state" WHERE "id" = 1').fetchone()
        return int(row[0]) if row and row[0] is not None else None
    except (sqlite3.DatabaseError, TypeError, ValueError):
        return None
    finally:
        db.close()


def changelog_seq(path):
    """The last changelog row's number; cheap, unlike inspect(). 0 when there is none."""
    try:
        db = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
    except sqlite3.Error:
        return 0
    try:
        (seq,) = db.execute('SELECT COALESCE(MAX("seq"), 0) FROM "mapit_changelog"').fetchone()
        return int(seq)
    except sqlite3.DatabaseError:
        return 0
    finally:
        db.close()


# --- recovery at start (C6) --------------------------------------------------------------------------

PART_REMOVED = "part_removed"
RECORDED = "recorded"
SET_ASIDE = "set_aside"
RECORD_DROPPED = "record_dropped"


def recover(copies, folder, host_set):
    """Tidy what a crash may have left; a list of (what happened, path) to tell the person.

    Touches only names this plugin writes, in the download folder: a .part is removed;
    a copy renamed but never recorded is recorded if it passes the check again, and
    otherwise renamed aside with " (unchecked)" so it is never mistaken for one; a
    record whose file is gone is dropped.
    """
    events = []
    for copy in copies.all():
        if not os.path.exists(copy.path):
            copies.drop(copy.path)
            events.append((RECORD_DROPPED, copy.path))
    if not folder or not os.path.isdir(folder):
        return events
    for name in sorted(os.listdir(folder)):
        path = os.path.join(folder, name)
        if name.endswith(PART_SUFFIX) and COPY_NAME.fullmatch(name[: -len(PART_SUFFIX)]):
            os.remove(path)
            events.append((PART_REMOVED, path))
        elif COPY_NAME.fullmatch(name) and copies.by_path(path) is None and os.path.isfile(path):
            found = inspect(path)
            id8 = re.search(r"\(view, ([0-9a-f]{8})\)", name).group(1)
            if found.problem is None and found.project_id.lower().startswith(id8):
                title = name.split(" (view, ")[0]
                copies.record(new_copy(path, host_set, found.project_id, found.org_id, None,
                                       found.schema_hash, found.changelog_seq, title))
                mark_read_only(path)
                events.append((RECORDED, path))
            else:
                aside = path[: -len(".gpkg")] + " (unchecked).gpkg"
                rename_no_replace(path, aside)
                events.append((SET_ASIDE, aside))
    return events
