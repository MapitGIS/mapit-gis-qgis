# Copyright (c) 2026 Mapit GIS Ltd.
# SPDX-License-Identifier: GPL-3.0-or-later
#
# Mapit GIS Ltd. licenses this file under the GNU General Public License, version 3 or (at
# your option) any later version, because the Mapit GIS QGIS plugin carries it. The rest of
# mapit-geopackage-schema is proprietary.
"""
The reference Mapit sync client, in Python.

It is the client half of geopackage-service docs/sync-protocol.md, run against a
real SQLite GeoPackage with the statements from sql/sync/. The conformance runner
(runner.py) drives it against a scripted server, and it is written to become the
QGIS client: nothing in here knows about scenarios, fixtures or expectations.

Pure stdlib. The statements come from sync_extension.py beside it, generated from
sql/sync/ by scripts/generate_sync_extension.py, so this file and that one are all
a client needs. Three things are supplied from outside, the same three every
platform supplies:

  Transport  sends one HTTP request (a JSON body as UTF-8 bytes) and returns
             (status, headers, body bytes), or raises NetworkError when no answer arrived
  Journal    keeps the one outstanding push chunk (its key, its exact body and
             the rows it accounts for) and the rejected list, across restarts
  Index      re-indexes the tables a pulled page touched (QGIS: nothing to do)

The rules this file implements are listed in conformance/README.md, and each is
marked where it is enforced with "RULE n".
"""

from __future__ import annotations

import base64
import json
import math
import re
import sqlite3
from dataclasses import dataclass, field
from typing import Any, Callable, Optional, Protocol

# Generated from sql/sync/, the source of truth. Inside a package (the QGIS plugin) it is the
# module beside this one; run from this folder, it is on the path already.
if __package__:
    from . import sync_extension as gen
else:
    import sync_extension as gen

PULL_LIMIT = 200     # rows a pull page asks for; a client may ask for up to PULL_LIMIT_MAX
PULL_LIMIT_MAX = 1000  # the service's own ceiling (geopackage-service Pull)
CHUNK_MAX_CHANGES = 200
CHUNK_MAX_BYTES = 1024 * 1024
MAX_ATTEMPTS = 3

RESULT_STATUSES = {"applied", "merged", "conflict", "ignored", "rejected"}
REFUSED_BY_BODY = {400, 413, 422}             # RULE 11: never applied, whatever came before
REFUSED_THIS_ATTEMPT = {401, 403, 404, 409}   # RULE 11: this attempt not applied; an earlier one may have been

# RULE 13: the only statements a release may carry, exactly what the service's delta produces.
ALLOWED_DDL = [
    re.compile(r'CREATE TABLE IF NOT EXISTS "(?:[^"]|"")+" \(.*\)', re.S),
    re.compile(r'ALTER TABLE "(?:[^"]|"")+" ADD COLUMN .+', re.S),
    re.compile(r'INSERT OR IGNORE INTO gpkg_contents \(.*', re.S),
    re.compile(r'INSERT OR IGNORE INTO gpkg_geometry_columns \(.*', re.S),
]


def ddl_allowed(sql: str) -> bool:
    """RULE 13: one statement of an allowed shape, no second statement after a semicolon."""
    if not any(p.fullmatch(sql) for p in ALLOWED_DDL):
        return False
    quote = None
    for i, ch in enumerate(sql):
        if quote is not None:
            if ch == quote:
                quote = None
        elif ch in ("'", '"'):
            quote = ch
        elif ch == ";":
            return sql[i + 1:].strip() == ""
    return quote is None


GEOMETRY_TYPES = {
    "BLOB", "GEOMETRY", "POINT", "LINESTRING", "POLYGON", "MULTIPOINT", "MULTILINESTRING",
    "MULTIPOLYGON", "GEOMETRYCOLLECTION", "CURVE", "SURFACE", "CURVEPOLYGON", "MULTICURVE", "MULTISURFACE",
}


# ---------------------------------------------------------------------------
# The SQL, from the generated sync_extension.py
# ---------------------------------------------------------------------------

class Sql:
    def __init__(self) -> None:
        self.install, self.tracked, self.child, roles = gen.INSTALL, gen.TRACKED, gen.CHILD, gen.ROLES
        self.roles = roles
        self.upgrade = gen.UPGRADE
        self.state = gen.SYNC_STATE
        self.lock = gen.LOCK
        self.draft = gen.DRAFT
        self.children = {c["table"]: c for c in roles["child"]}
        self.media = gen.MEDIA
        self.device_view = roles["device_view"]
        self.placeholder = bytes.fromhex(self.media["placeholder"])

    def role_of(self, table: str) -> str:
        return gen.role_of(self.roles, table)


SQL = Sql()


def q(ident: str) -> str:
    return '"' + ident.replace('"', '""') + '"'


# ---------------------------------------------------------------------------
# Wire values
# ---------------------------------------------------------------------------

class BadValue(ValueError):
    """A value that cannot travel, or does not fit the column it is for."""


def encode_value(v: Any) -> Any:
    """RULE 9: a stored value on the wire, by its storage class."""
    if isinstance(v, (bytes, bytearray, memoryview)):
        return base64.b64encode(bytes(v)).decode("ascii")
    if isinstance(v, float) and not math.isfinite(v):
        raise BadValue(f"a number that is not finite ({v}) cannot be sent")   # RULE 14: Infinity is not JSON
    return v


def decode_value(declared: str, raw: Any) -> Any:
    """RULE 9: a wire value into a column, by the column's declared type (the service's rule)."""
    if raw is None:
        return None
    typ = declared.upper()
    if typ in GEOMETRY_TYPES:
        if not isinstance(raw, str):
            raise ValueError("blob must be a base64 string")
        return base64.b64decode(raw)
    if "INT" in typ or typ == "BOOLEAN":
        if isinstance(raw, bool) or not isinstance(raw, (int, float)) or float(raw) != int(raw):
            raise ValueError("integer expected")
        return int(raw)
    if typ in ("REAL", "DOUBLE", "FLOAT") or typ.startswith("DOUBLE") or typ.startswith("FLOAT"):
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            raise ValueError("number expected")
        return float(raw)
    if isinstance(raw, str):
        return raw
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return json.dumps(raw)
    raise ValueError("string expected")


def set_json_int(text: Any, path: str, value: int) -> Any:
    """Set a top-level key ("$.rowId") in a JSON object held as text; anything else is left as it is."""
    if not isinstance(text, str) or not path.startswith("$.") or "." in path[2:]:
        return text
    try:
        obj = json.loads(text)
    except ValueError:
        return text
    if not isinstance(obj, dict):
        return text
    obj[path[2:]] = value
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)


# ---------------------------------------------------------------------------
# What the platform supplies
# ---------------------------------------------------------------------------

class NetworkError(Exception):
    """No HTTP answer arrived: the request may or may not have reached the service."""


@dataclass
class Response:
    status: int
    headers: dict
    body: bytes


class Transport(Protocol):
    def request(self, method: str, path: str, body: Optional[bytes]) -> Response: ...


@dataclass
class Chunk:
    key: str
    body: dict
    members: list  # [(table, uuid, max_seq)]


class Journal(Protocol):
    def load_chunk(self) -> Optional[Chunk]: ...
    def save_chunk(self, chunk: Chunk) -> None: ...
    def clear_chunk(self) -> None: ...
    def add_rejected(self, entries: list) -> None: ...


class MemoryJournal:
    def __init__(self) -> None:
        self.chunk: Optional[Chunk] = None
        self.rejected: list = []

    def load_chunk(self) -> Optional[Chunk]:
        return self.chunk

    def save_chunk(self, chunk: Chunk) -> None:
        self.chunk = Chunk(chunk.key, json.loads(json.dumps(chunk.body)), list(chunk.members))

    def clear_chunk(self) -> None:
        self.chunk = None

    def add_rejected(self, entries: list) -> None:
        for e in entries:
            if not any(r["key"] == e["key"] and r["table"] == e["table"] and r["uuid"] == e["uuid"] for r in self.rejected):
                self.rejected.append(e)


# ---------------------------------------------------------------------------
# The API: paths, retries, typed failures
# ---------------------------------------------------------------------------

@dataclass
class Failure(Exception):
    kind: str                   # network | http | client
    status: Optional[int] = None
    code: Optional[str] = None
    detail: Optional[str] = None  # for the screen and the log; not part of the compared result

    def as_dict(self) -> dict:
        d: dict = {"kind": self.kind}  # detail stays out: the result compares kind, status and code
        if self.status is not None:
            d["status"] = self.status
        if self.code is not None:
            d["code"] = self.code
        return d


def retryable(f: Failure) -> bool:
    """RULE 12: only an answer that says "try again" is retried."""
    return f.kind == "network" or f.status == 503 or (f.status == 409 and f.code in ("lease_held", "head_stale"))


def outcome_unknown(f: Failure) -> bool:
    """RULE 11: whether a failed push attempt may have been applied on the service."""
    return f.kind != "http" or (f.status not in REFUSED_BY_BODY and f.status not in REFUSED_THIS_ATTEMPT)


def retry_after(value: Any, attempt: int) -> float:
    """RULE 12: the seconds a Retry-After asks for; anything else (an HTTP date, a negative or
    non-finite number) waits the attempt number, as the apps do."""
    try:
        wait = float(value)
    except (TypeError, ValueError):
        return float(attempt)
    return wait if math.isfinite(wait) and wait >= 0 else float(attempt)



_UNRESERVED = frozenset(b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")


def percent_encode(value: str) -> str:
    """RFC 3986 percent-encoding of a query value: unreserved characters as they are, every
    other UTF-8 byte as %XX in capitals (a space is %20), as Android and iOS send it. By hand,
    not urllib: the QGIS plugin, which runs this file, keeps urllib to its network module."""
    return "".join(chr(b) if b in _UNRESERVED else f"%{b:02X}" for b in value.encode("utf-8"))

class Api:
    def __init__(self, transport: Transport, project_id: str, install_id: str, sleep: Callable[[float], None],
                 pull_limit: int = PULL_LIMIT) -> None:
        if not 1 <= pull_limit <= PULL_LIMIT_MAX:
            raise ValueError(f"pull_limit must be from 1 to {PULL_LIMIT_MAX}")
        self.t = transport
        self.pid = project_id
        self.install_id = install_id
        self.sleep = sleep
        self.pull_limit = pull_limit

    def _call(self, method: str, path: str, body: Optional[dict] = None, failed: Callable[[Failure], None] = lambda f: None) -> Any:
        last: Optional[Failure] = None
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                r = self.t.request(method, path, None if body is None else json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
            except NetworkError:
                last = Failure("network")
                failed(last)
            else:
                try:
                    parsed = json.loads(r.body) if r.body else None
                except ValueError:
                    parsed = None
                if 200 <= r.status < 300:
                    if not isinstance(parsed, dict):
                        # A 2xx this client cannot read (a proxy's page): the outcome is unknown.
                        last = Failure("client", None, "bad_response", "unreadable answer")
                        failed(last)
                        raise last
                    return parsed
                code = parsed.get("code") if isinstance(parsed, dict) else None
                message = parsed.get("error") if isinstance(parsed, dict) else None
                last = Failure("http", r.status, code, message)
                failed(last)
                if not retryable(last):
                    raise last
                wait = r.headers.get("Retry-After") if isinstance(r.headers, dict) else None
                if attempt < MAX_ATTEMPTS:
                    self.sleep(retry_after(wait, attempt))
                continue
            if attempt < MAX_ATTEMPTS:
                self.sleep(float(attempt))
        if last is None:                              # never: MAX_ATTEMPTS is at least 1
            raise Failure("client", None, "internal")
        raise last

    def pull(self, since: int, cursor: Optional[dict]) -> dict:
        # install_id: the service leaves out this install's own applied changes (rule 16).
        path = f"/v1/projects/{self.pid}/pull?since={since}&limit={self.pull_limit}&install_id={self.install_id}"
        if cursor:
            path += f"&cursor_version={cursor['version']}&cursor_uuid={cursor['uuid']}"
            # The table breaks a tie between two rows sharing a uuid at one version
            # (geopackage-service, Fable review 3, L9), percent-encoded as RFC 3986 says.
            # Left out when the service sent none, or when it could not be sent safely:
            # then a row comes twice, never goes missing.
            table = cursor.get("table") or ""
            if table and len(table) <= 255 and not any(ord(c) < 32 or ord(c) == 127 for c in table):
                path += f"&cursor_table={percent_encode(table)}"
        return self._call("GET", path)

    def push(self, body: dict, failed: Callable[[Failure], None] = lambda f: None) -> dict:
        return self._call("POST", f"/v1/projects/{self.pid}/push", body, failed)

    def project(self) -> dict:
        return self._call("GET", f"/v1/projects/{self.pid}")

    def schema_delta(self, from_release: int, to_release: int) -> dict:
        return self._call("GET", f"/v1/projects/{self.pid}/schema-delta?from={from_release}&to={to_release}")


# ---------------------------------------------------------------------------
# The file
# ---------------------------------------------------------------------------

@dataclass
class Table:
    name: str
    pk: str
    types: dict  # column -> declared type, in table order


def table_info(db: sqlite3.Connection, name: str) -> Optional[Table]:
    rows = db.execute("SELECT name, type, pk FROM pragma_table_info(?)", (name,)).fetchall()
    if not rows:
        return None
    pk = next((r[0] for r in rows if r[2] == 1), None)
    if pk is None:
        return None
    return Table(name, pk, {r[0]: (r[1] or "") for r in rows})


def feature_tables(db: sqlite3.Connection) -> dict:
    """RULE 19: every tracked table in the file. The collected and child tables registered as
    features with a geometry column, role decides, as the service finds them (geopackage-service
    internal/gpkg/gpkg.go FeatureTables), so a features row with no geometry column is not
    expected to carry triggers the service never installed; and every child table by name
    whatever its data_type (the media table is an attributes table)."""
    out = {}
    for (name,) in db.execute("SELECT DISTINCT c.table_name FROM gpkg_contents c JOIN gpkg_geometry_columns g "
                              "ON g.table_name = c.table_name WHERE c.data_type = 'features' ORDER BY c.table_name"):
        if SQL.role_of(name) in ("collected", "child"):
            t = table_info(db, name)
            if t is not None:
                out[name] = t
    for child in SQL.roles["child"]:
        if child["table"] not in out:
            t = table_info(db, child["table"])
            if t is not None:
                out[child["table"]] = t
    return out


def wire_excluded(table: str) -> set:
    """RULE 19: the columns of a child that never travel, either way, LOWER-CASED: compare a
    column's name with `.lower()`, because SQLite reads identifiers without case and the iOS
    app spells SOURCE as source (media_table_in_lower_case_installs_and_keeps_the_path_behind)."""
    return {c.lower() for c in (SQL.children.get(table) or {}).get("wire_excluded_columns", [])}


def has_column(db: sqlite3.Connection, table: str, column: str) -> bool:
    """Case-insensitive, as SQLite's identifiers are: a case-sensitive check finds no DATE in a
    table holding date, adds it, and SQLite refuses the duplicate."""
    return db.execute("SELECT count(*) FROM pragma_table_info(?) WHERE name = ? COLLATE NOCASE", (table, column)).fetchone()[0] > 0


def install_extension(db: sqlite3.Connection) -> None:
    """The whole install / reinstall / upgrade sequence of docs/sync-extension.md. Caller holds the transaction."""
    for s in SQL.install:
        db.execute(s)
    for table, column, stmt in SQL.upgrade:
        if not has_column(db, table, column):
            db.execute(stmt)
    # RULE 19: a media table gains the columns it lacks before it is tracked.
    if table_info(db, SQL.media["spec"]["table"]) is not None:
        for table, column, stmt in SQL.media["columns"]:
            if not has_column(db, table, column):
                db.execute(stmt)
    tables = feature_tables(db)
    for t in tables.values():
        if not has_column(db, t.name, "uuid"):
            for s in SQL.tracked["add_column"]:
                db.execute(gen.render(s, t.name, t.pk))
        for s in SQL.tracked["refresh"] + SQL.tracked["install"]:
            db.execute(gen.render(s, t.name, t.pk))
    for child in SQL.roles["child"]:
        ct = tables.get(child["table"])
        if ct is None:
            continue
        v = gen.child_vars(child, ct.pk)
        if not has_column(db, ct.name, child["link_column"]):
            for s in SQL.child["child_add_column"]:
                db.execute(gen.render_vars(s, v))
        for s in SQL.child["child_install"]:
            db.execute(gen.render_vars(s, v))
        for parent in tables.values():
            if SQL.role_of(parent.name) != "collected":
                continue
            for s in SQL.child["child_link"]:
                db.execute(gen.render_vars(s, gen.child_vars(child, ct.pk, parent.name, parent.pk)))


def drop_layer(db: sqlite3.Connection, table: str) -> None:
    """RULE 21: remove a layer the release lists in dropped_tables, with fixed statements, in the
    release's transaction and before its DDL (geopackage-service gpkgdiff.DropLayer): every
    trigger on the table and the child link triggers that name it (they sit on the child and
    would fail every later insert into it), its R-tree, the table, its rows in the NGA index
    and the GeoPackage registers, its AUTOINCREMENT counter and its layer settings row. A
    table already gone is nothing to do."""
    geom = db.execute("SELECT column_name FROM gpkg_geometry_columns WHERE table_name = ?", (table,)).fetchone()
    if db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone() is None and geom is None:
        return
    links = [f"mapit_link_{c}_{table}{s}" for c in SQL.children for s in ("_i", "_u")]
    marks = ", ".join("?" for _ in links)
    triggers = [r[0] for r in db.execute(
        f"SELECT name FROM sqlite_master WHERE type = 'trigger' AND (tbl_name = ? OR name IN ({marks})) ORDER BY name",  # nosec B608  # placeholders only
        [table, *links])]
    for t in triggers:
        db.execute(f"DROP TRIGGER IF EXISTS {q(t)}")
    if geom is not None:
        db.execute(f"DROP TABLE IF EXISTS {q('rtree_' + table + '_' + geom[0])}")
    db.execute(f"DROP TABLE IF EXISTS {q(table)}")
    for reg, col in (("nga_geometry_index", "table_name"), ("nga_table_index", "table_name"),
                     ("gpkg_extensions", "table_name"), ("gpkg_data_columns", "table_name"),
                     ("gpkg_metadata_reference", "table_name"), ("gpkg_ogr_contents", "table_name"),
                     ("gpkg_geometry_columns", "table_name"), ("gpkg_contents", "table_name"),
                     ("sqlite_sequence", "name")):
        if db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (reg,)).fetchone():
            db.execute(f"DELETE FROM {q(reg)} WHERE {q(col)} = ?", (table,))  # nosec B608  # fixed names, quoted by q(); value bound
    info = table_info(db, "mapitgis_layers_info")
    if info is not None:
        for col in ("tableName", "table_name"):
            if col in info.types:
                db.execute(f"DELETE FROM \"mapitgis_layers_info\" WHERE {q(col)} = ?", (table,))  # nosec B608  # fixed names; value bound
                break


def json_top_level(text: Any) -> Optional[dict]:
    """The top-level keys of a JSON object held as text, each with its parsed value and the span
    of its value in the text: {key: (value, start, end)}. None when the text is not an object."""
    if not isinstance(text, str):
        return None
    dec = json.JSONDecoder()
    ws = " \t\n\r"
    i, n = 0, len(text)

    def skip(j: int) -> int:
        while j < n and text[j] in ws:
            j += 1
        return j

    i = skip(i)
    if i >= n or text[i] != "{":
        return None
    out: dict = {}
    i = skip(i + 1)
    if i < n and text[i] == "}":
        return out if skip(i + 1) == n else None
    try:
        while True:
            key, i = dec.raw_decode(text, i)
            if not isinstance(key, str):
                return None
            i = skip(i)
            if i >= n or text[i] != ":":
                return None
            start = skip(i + 1)
            value, end = dec.raw_decode(text, start)
            out[key] = (value, start, end)
            i = skip(end)
            if i < n and text[i] == ",":
                i = skip(i + 1)
                continue
            if i < n and text[i] == "}":
                return out if skip(i + 1) == n else None
            return None
    except ValueError:
        return None


def same_json(a: Any, b: Any) -> bool:
    """Equal as JSON values: true and 1 differ."""
    return type(a) is type(b) and a == b


def set_json_keys(text: str, values: dict) -> str:
    """Set top-level keys in a JSON object held as text, touching nothing else: a key present
    has its value's text replaced, a key absent is added before the closing brace. A key whose
    value is already the same is left as written, so nothing to change returns the text itself."""
    keys = json_top_level(text)
    if keys is None:
        return text
    edits = []   # (start, end, replacement)
    added = []
    for k, v in values.items():
        if k in keys:
            if not same_json(keys[k][0], v):
                edits.append((keys[k][1], keys[k][2], json.dumps(v, ensure_ascii=False)))
        else:
            added.append(json.dumps(k, ensure_ascii=False) + ":" + json.dumps(v, ensure_ascii=False))
    if added:
        close = text.rindex("}")
        lead = "," if keys else ""
        edits.append((close, close, lead + ",".join(added)))
    for start, end, rep in sorted(edits, reverse=True):
        text = text[:start] + rep + text[end:]
    return text


# RULE 22: what a layer's view key means when its JSON does not name it (Android LayerInfo:
# isActive false, isVisible true), which is also what a layer new to the device takes.
DEVICE_VIEW_DEFAULTS = {"isActive": False, "isVisible": True}


def keep_device_view(device: dict, released: list) -> list:
    """RULE 22: a release's layer settings with this device's own view kept.

    `device` maps each layer this device already had to its current layerInfoJson; `released`
    is [(layer, layerInfoJson)] in the release's order. Returns the layerInfoJson texts to
    write, in that order. A layer the device had keeps its own effective value of each
    DEVICE_VIEW_KEYS key, a key its own JSON lacks being the default and never the released
    value (Android writes layer settings without defaults, so a visible, inactive layer usually
    names neither key); a layer new to the device is inactive and visible. When that leaves more than one layer active, only the layers that
    were active on this device stay active; none active is left so. A key a JSON does not name
    reads as DEVICE_VIEW_DEFAULTS. The released text is kept byte for byte except for the
    values that differ, so a release that changes nothing of the view is written as sent."""
    keys = list(gen.DEVICE_VIEW_KEYS)

    def effective(parsed: dict, k: str) -> Any:
        return parsed[k][0] if k in parsed else DEVICE_VIEW_DEFAULTS.get(k)

    was_active = {layer for layer, text in device.items() if effective(json_top_level(text) or {}, "isActive") is True}
    parsed = [json_top_level(text) if layer is not None else None for layer, text in released]
    view = []   # per row: {key: value it must end with}, or None to leave the row alone
    for (layer, _), rel in zip(released, parsed):
        if rel is None:
            view.append(None)
            continue
        if layer in device:
            mine = json_top_level(device[layer]) or {}
            view.append({k: effective(mine, k) for k in keys})
        else:
            view.append({k: DEVICE_VIEW_DEFAULTS.get(k) for k in keys})
    on = [i for i, v in enumerate(view) if v is not None and v.get("isActive") is True]
    if len(on) > 1:
        for i in on:
            if released[i][0] not in was_active:
                view[i]["isActive"] = False
    out = []
    for (layer, text), rel, v in zip(released, parsed, view):
        if v is None:
            out.append(text)
            continue
        change = {k: x for k, x in v.items() if not same_json(effective(rel, k), x)}
        out.append(set_json_keys(text, change) if change else text)
    return out


def verify_extension(db: sqlite3.Connection) -> dict:
    """RULE 1: what verify-on-open finds. {"identity_lost": [tables], "missing": [object names]}."""
    tables = feature_tables(db)
    lost, missing = [], []
    expected = []
    for t in tables.values():
        if not has_column(db, t.name, "uuid"):
            if t.name == SQL.media["spec"]["table"]:
                # RULE 19: not lost identity. Every media row is born on a phone and none of a
                # file without the column ever reached the service, so the install may mint.
                missing.append(f"{t.name}.uuid")
                continue
            lost.append(t.name)
            continue
        expected += [(k, gen.render_name(n, t.name, t.pk), gen.render(s, t.name, t.pk))
                     for k, n, s in gen.expected_from_install(SQL.tracked["install"])]
    for child in SQL.roles["child"]:
        ct = tables.get(child["table"])
        if ct is None or ct.name in lost:
            continue
        v = gen.child_vars(child, ct.pk)
        expected += [(k, gen.render_name_vars(n, v), gen.render_vars(s, v)) for k, n, s in gen.expected_from_install(SQL.child["child_install"])]
        for parent in tables.values():
            if SQL.role_of(parent.name) != "collected":
                continue
            pv = gen.child_vars(child, ct.pk, parent.name, parent.pk)
            expected += [(k, gen.render_name_vars(n, pv), gen.render_vars(s, pv)) for k, n, s in gen.expected_from_install(SQL.child["child_link"])]
    for kind, name, stmt in expected:
        row = db.execute("SELECT type, sql FROM sqlite_master WHERE name = ?", (name,)).fetchone()
        if row is None or row[0] != kind or row[1] != stmt:
            missing.append(name)
    return {"identity_lost": lost, "missing": missing}


# ---------------------------------------------------------------------------
# The engine
# ---------------------------------------------------------------------------

@dataclass
class SyncResult:
    pulled: int = 0
    skipped: int = 0
    pushed: int = 0
    applied: int = 0
    merged: int = 0
    conflicts: int = 0
    ignored: int = 0
    rejected: int = 0
    replayed: int = 0
    schema_updated: bool = False
    closed: bool = False
    error: Optional[dict] = None

    def as_dict(self) -> dict:
        return dict(self.__dict__)


class Stop(Exception):
    def __init__(self, failure: Failure) -> None:
        super().__init__(failure.as_dict())
        self.failure = failure


class UnknownSchema(Exception):
    """A pulled page names a table or column this file does not have: a release moved on."""


class SchemaMismatch(Exception):
    pass


class ProjectClosed(Exception):
    """RULE 18: the project was closed; nothing more is sent."""


BEHIND_FLOOR = "behind_floor"


def is_behind_floor(f: Failure) -> bool:
    """RULE 23: the pull was refused because the deletion markers this copy needs are gone."""
    return f.kind == "http" and f.status == 409 and f.code == BEHIND_FLOOR


def client_stop(code: str, detail: Optional[str] = None) -> Stop:
    return Stop(Failure("client", None, code, detail))


class SyncEngine:
    def __init__(self, db: sqlite3.Connection, transport: Transport, journal: Journal, *, project_id: str,
                 install_id: str, new_id: Callable[[], str], sleep: Callable[[float], None] = lambda s: None,
                 reindex: Callable[[set], None] = lambda tables: None, pull_limit: int = PULL_LIMIT) -> None:
        """pull_limit: rows a pull page asks for. The phones keep PULL_LIMIT; a desktop client
        receiving a colleague's large push asks for more, because each page is a round trip
        (device test, 2026-10-07: 20,000 polygons were 90 pages of 200 to the QGIS plugin)."""
        if db.isolation_level is not None:
            raise ValueError("open the connection with isolation_level=None: the engine owns its transactions")
        self.db = db
        self.api = Api(transport, project_id, install_id, sleep, pull_limit)
        self.journal = journal
        self.project_id = project_id
        self.install_id = install_id
        self.new_id = new_id
        self.reindex = reindex
        self._schema_updated = False
        self._repull = False
        self.result = SyncResult()

    # -- the cycle ------------------------------------------------------------

    def sync(self) -> SyncResult:
        return self._run(self._sync, forget_deleted=True)

    def pull(self) -> SyncResult:
        """Receive only: verify, the project, a newer release, every page. Never the journal, a
        push or mark_synced, whatever the file holds: a pending edit stays pending and an
        outstanding chunk stays outstanding (the QGIS plugin's view copies, qgis-plugin D40)."""
        return self._run(self._pull, forget_deleted=False)

    def _run(self, cycle: Callable[[], None], forget_deleted: bool) -> SyncResult:
        self.result = SyncResult()
        self._schema_updated = False
        self._repull = False
        try:
            cycle()
        except UnknownSchema as e:
            self.result.error = client_stop("schema_unresolved", str(e)).failure.as_dict()
        except Stop as s:
            if forget_deleted:
                self._forget_if_deleted(s.failure)
            self.result.error = s.failure.as_dict()
        except Failure as f:
            if forget_deleted:
                self._forget_if_deleted(f)
            self.result.error = f.as_dict()
        except BadValue as e:
            self.result.error = client_stop("bad_value", str(e)).failure.as_dict()
        return self.result

    def _pull(self) -> None:
        self._preflight()
        project = self.api.project()
        if project.get("status") == "closed":
            self.result.closed = True                 # RULE 18: still pull the final state
        if int(project.get("release_version", 0)) > int(self._lock()[2]):
            self._update_schema(project)              # RULE 17: a newer release first, before any page
        self._pull_all()

    def _sync(self) -> None:
        self._preflight()
        outstanding = self.journal.load_chunk()
        if outstanding is not None:              # RULE 11: finish the last push before anything else
            try:
                self._send_chunk(outstanding, resend=True)
            except SchemaMismatch:
                self._update_schema()             # its rows are still pending; the push below sends them
            except ProjectClosed:
                self.result.closed = True         # RULE 18: still pull the final state below
        if not self._schema_updated:              # RULE 17: a newer release first, before any page
            project = self.api.project()
            if project.get("status") == "closed":
                self.result.closed = True         # RULE 18
            lock = self._lock()
            if int(project.get("release_version", 0)) > int(lock[2]):
                self._update_schema(project)
        try:
            self._pull_all()
        except Failure as f:
            # RULE 23: this copy is behind the service's deletion-marker floor (geopackage-service
            # F18). Send everything pending first, so the service keeps this device's additions and
            # edits (it records stale deletes as conflicts), then stop with behind_floor: the
            # platform downloads the project again. A closed project sends nothing (RULE 18).
            if not is_behind_floor(f) or self.result.closed:
                raise
            try:
                self._push_all()
            except ProjectClosed:
                self.result.closed = True
            raise
        if not self.result.closed:
            try:
                self._push_all()
            except ProjectClosed:
                self.result.closed = True
                self._repull = False
        if self._repull:                          # RULE 10
            self._pull_all()

    def _forget_if_deleted(self, f: Failure) -> None:
        """RULE 18: a deleted project has nothing left to receive a chunk; the rows stay as they are."""
        if f.kind == "http" and f.status == 410 and f.code == "project_deleted":
            self.journal.clear_chunk()

    def _preflight(self) -> None:
        if self.db.execute(SQL.draft["exists"]).fetchone() is not None:
            raise client_stop("draft_file")
        if self.db.execute(SQL.lock["exists"]).fetchone() is None or self._lock() is None:
            raise client_stop("not_a_cloud_project")
        if self._lock()[0] != self.project_id:
            raise client_stop("wrong_project")
        report = verify_extension(self.db)
        if report["identity_lost"]:
            raise client_stop("identity_lost")
        if report["missing"]:
            raise client_stop("extension_damaged")
        if self.db.execute('SELECT 1 FROM "mapit_changelog_state" WHERE "id" = 1').fetchone() is None:
            # RULE 1: without the state row nothing is logged and there is no watermark
            raise client_stop("state_row_missing")

    def _lock(self) -> Optional[tuple]:
        return self.db.execute(SQL.lock["read"]).fetchone()

    def _watermark(self) -> int:
        return int(self.db.execute(SQL.state["watermark_read"]).fetchone()[0])

    # -- pull -----------------------------------------------------------------

    def _pull_all(self) -> None:
        since = self._watermark()
        cursor = None
        while True:
            page = self.api.pull(since, cursor)
            try:
                self._apply_page(page)
            except UnknownSchema:
                if self._schema_updated:
                    raise
                self._update_schema()
                self._apply_page(page)                # the same page, now the file can hold it
            cursor = page.get("next")
            if not cursor:
                return

    def _check_page(self, page: dict, tables: dict) -> None:
        for r in page.get("rows", []):
            if not r.get("deleted") and not isinstance(r.get("row"), dict):
                # The head could not read the row and left it out: never a bare uuid row.
                raise client_stop("bad_response", f"no data for {r.get('table')} {r.get('uuid')}")
            t = tables.get(r["table"])
            if t is None:
                raise UnknownSchema(r["table"])
            for col in (r.get("row") or {}):
                if col not in t.types:
                    raise UnknownSchema(f"{r['table']}.{col}")

    def _apply_page(self, page: dict) -> None:
        tables = feature_tables(self.db)
        self._check_page(page, tables)
        rows = page.get("rows", [])
        # RULE 5: parents before children, whatever order the page is in
        ordered = [r for r in rows if SQL.role_of(r["table"]) != "child"] + [r for r in rows if SQL.role_of(r["table"]) == "child"]
        touched: set = set()
        pulled = skipped = 0
        nxt = page.get("next")
        current = self._watermark()
        # RULE 4: the page's own watermark; from a service without one, the head after the last
        # page and one below the cursor's version after any other. Never lower than it was.
        if page.get("watermark") is not None:
            new_wm = int(page["watermark"])
        else:
            new_wm = int(page["head_version"]) if not nxt else int(nxt["version"]) - 1
        new_wm = max(current, new_wm)
        db = self.db
        db.execute("BEGIN")
        try:
            db.execute('UPDATE "mapit_changelog_state" SET "enabled" = 0 WHERE "id" = 1')      # RULE 2
            for r in ordered:
                t = tables[r["table"]]
                if db.execute(SQL.state["pending_exists"], (t.name, r["uuid"])).fetchone():  # RULE 3
                    skipped += 1
                    continue
                if r.get("deleted"):
                    db.execute(f'DELETE FROM {q(t.name)} WHERE "uuid" = ?', (r["uuid"],))  # nosec B608  # names from the file, quoted by q(); values bound
                else:
                    self._upsert(t, r["uuid"], r.get("row") or {}, tables)
                touched.add(t.name)
                pulled += 1
            self._resolve_orphans(tables)
            db.execute('UPDATE "mapit_changelog_state" SET "enabled" = 1 WHERE "id" = 1')
            if db.execute(SQL.state["watermark_set"], (new_wm,)).rowcount != 1:
                raise client_stop("state_row_missing")
            db.execute("COMMIT")
        except BaseException:
            db.execute("ROLLBACK")
            raise
        self.result.pulled += pulled
        self.result.skipped += skipped
        if touched:
            self.reindex(touched)

    def _upsert(self, t: Table, uuid: str, wire: dict, tables: dict) -> None:
        values = {}
        excluded = wire_excluded(t.name)
        for col, raw in wire.items():
            if col in (t.pk, "uuid") or col.lower() in excluded:                            # RULE 19: never taken from the wire
                continue
            try:
                values[col] = decode_value(t.types[col], raw)
            except ValueError as e:
                raise client_stop("bad_value") from e
        child = SQL.children.get(t.name)
        if child is not None:                                                         # RULE 6
            parent = tables.get(values.get(child["parent_table_column"]) or "")
            link = values.get(child["link_column"])
            fid = -1
            if parent is not None and SQL.role_of(parent.name) == "collected" and link:
                hit = self.db.execute(f'SELECT {q(parent.pk)} FROM {q(parent.name)} WHERE "uuid" = ?', (link,)).fetchone()  # nosec B608  # names from the file, quoted by q(); values bound
                if hit:
                    fid = int(hit[0])
            values[child["parent_fid_column"]] = fid
            if child.get("fid_json_column") and child["fid_json_column"] in values:
                values[child["fid_json_column"]] = set_json_int(values[child["fid_json_column"]], child["fid_json_path"], fid)
        cols = list(values)
        # RULE 2: whether the row exists is asked, never inferred from a changed-row count
        exists = self.db.execute(f'SELECT 1 FROM {q(t.name)} WHERE "uuid" = ?', (uuid,)).fetchone() is not None  # nosec B608  # names from the file, quoted by q(); values bound
        if exists:
            if cols:
                sets = ", ".join(f"{q(c)} = ?" for c in cols)
                self.db.execute(f'UPDATE {q(t.name)} SET {sets} WHERE "uuid" = ?', [values[c] for c in cols] + [uuid])  # nosec B608  # names from the file, quoted by q(); values bound
        else:
            if t.name == SQL.media["spec"]["table"] and "data" in t.types:
                values["data"] = SQL.placeholder                                     # RULE 19: NOT NULL, and no photo arrives
                cols = list(values)
            names = ", ".join(q(c) for c in cols + ["uuid"])
            marks = ", ".join("?" for _ in cols + ["uuid"])
            self.db.execute(f"INSERT INTO {q(t.name)} ({names}) VALUES ({marks})", [values[c] for c in cols] + [uuid])  # nosec B608  # names from the file, quoted by q(); values bound
        if child is not None:
            # The link triggers recompute the link from featureId, which is -1 for an absent
            # parent. Put back the uuid the wire carried, so the parent can be found later.
            self.db.execute(f'UPDATE {q(t.name)} SET {q(child["link_column"])} = ? WHERE "uuid" = ?', (values.get(child["link_column"]), uuid))  # nosec B608  # names from the file, quoted by q(); values bound

    def _resolve_orphans(self, tables: dict) -> None:
        """RULE 6: a child held with featureId -1 whose parent has now arrived gets its local fid."""
        for child in SQL.roles["child"]:
            ct = tables.get(child["table"])
            if ct is None:
                continue
            pc, fc, lc = child["parent_table_column"], child["parent_fid_column"], child["link_column"]
            jc = child.get("fid_json_column")
            cols = [ct.pk, pc, lc] + ([jc] if jc and jc in ct.types else [])
            sel = ", ".join(q(c) for c in cols)
            for row in self.db.execute(f"SELECT {sel} FROM {q(ct.name)} WHERE {q(fc)} = -1 AND {q(lc)} IS NOT NULL").fetchall():  # nosec B608  # names from the file, quoted by q(); values bound
                parent = tables.get(row[1] or "")
                if parent is None or SQL.role_of(parent.name) != "collected":
                    continue
                hit = self.db.execute(f'SELECT {q(parent.pk)} FROM {q(parent.name)} WHERE "uuid" = ?', (row[2],)).fetchone()  # nosec B608  # names from the file, quoted by q(); values bound
                if not hit:
                    continue
                fid = int(hit[0])
                if len(row) > 3:
                    self.db.execute(f"UPDATE {q(ct.name)} SET {q(fc)} = ?, {q(jc)} = ? WHERE {q(ct.pk)} = ?",  # nosec B608  # names from the file, quoted by q(); values bound
                                    (fid, set_json_int(row[3], child["fid_json_path"], fid), row[0]))
                else:
                    self.db.execute(f"UPDATE {q(ct.name)} SET {q(fc)} = ? WHERE {q(ct.pk)} = ?", (fid, row[0]))  # nosec B608  # names from the file, quoted by q(); values bound
                self.db.execute(f"UPDATE {q(ct.name)} SET {q(lc)} = ? WHERE {q(ct.pk)} = ?", (row[2], row[0]))  # nosec B608  # names from the file, quoted by q(); values bound

    # -- push -----------------------------------------------------------------

    def _push_all(self) -> None:
        try:
            self._push_pending()
        except SchemaMismatch:
            if self._schema_updated:
                raise client_stop("schema_mismatch_unresolved")
            self._update_schema()
            try:
                self._push_pending()                  # RULE 13: new chunks, new keys
            except SchemaMismatch:
                raise client_stop("schema_mismatch_unresolved")

    def _push_pending(self) -> None:
        lock = self._lock()
        tables = feature_tables(self.db)
        pending = self.db.execute(SQL.state["pending"], (-1,)).fetchall()
        # RULE 7: created and deleted before any push: nothing to send, marked synced
        nothing = [p for p in pending if p[2] is None]
        if nothing:
            self._mark_synced([(p[0], p[1], p[4]) for p in nothing])
        changes: list = []
        members: list = []
        size = 0
        for table, uuid, op, base, max_seq in (p for p in pending if p[2] is not None):
            refused = None
            change = None
            if op != "D" and table not in tables:
                refused = "the table is no longer in this file"     # RULE 14: recorded, never silently dropped
            else:
                try:
                    change = self._change(tables.get(table), table, uuid, op, int(base))
                except BadValue as e:
                    refused = str(e)
            if refused is not None:
                self.journal.add_rejected([{"key": "", "table": table, "uuid": uuid, "detail": refused}])
                self.result.rejected += 1
            if change is None:
                self._mark_synced([(table, uuid, max_seq)])
                continue
            encoded = len(json.dumps(change, separators=(",", ":")).encode("utf-8")) + 1
            # RULE 8: a chunk closes at 200 changes or 1 MiB of encoded changes
            if changes and (len(changes) >= CHUNK_MAX_CHANGES or size + encoded > CHUNK_MAX_BYTES):
                self._send_new_chunk(lock, changes, members)
                changes, members, size = [], [], 0
            changes.append(change)
            members.append((table, uuid, max_seq))
            size += encoded
        if changes:
            self._send_new_chunk(lock, changes, members)

    def _change(self, t: Optional[Table], table: str, uuid: str, op: str, base: int) -> Optional[dict]:
        if op == "D":
            return {"table": table, "uuid": uuid, "op": "D", "base_version": base}
        if t is None:
            return None
        cols = [c for c in t.types if c not in (t.pk, "uuid")]
        child = SQL.children.get(table)
        if child is not None:
            cols = [c for c in cols if c != child["parent_fid_column"]]              # RULE 6: feature_uuid, never featureId
            cols = [c for c in cols if c.lower() not in wire_excluded(table)]                # RULE 19: the bytes and the path stay
        row = self.db.execute(f"SELECT {', '.join(q(c) for c in cols)} FROM {q(table)} WHERE \"uuid\" = ?", (uuid,)).fetchone()  # nosec B608  # names from the file, quoted by q(); values bound
        if row is None:
            # Logged as present, gone from the table (deleted while the triggers were absent).
            # Never on the server if it began with an insert; otherwise delete it there.
            return None if op == "I" else {"table": table, "uuid": uuid, "op": "D", "base_version": base}
        return {"table": table, "uuid": uuid, "op": op, "base_version": base,
                "row": {c: encode_value(v) for c, v in zip(cols, row)}}

    def _send_new_chunk(self, lock: tuple, changes: list, members: list) -> None:
        key = self.new_id()                           # RULE 11: minted once, before any attempt
        body = {"install_id": self.install_id, "idempotency_key": key, "schema_hash": lock[3], "changes": changes}
        chunk = Chunk(key, body, members)
        self.journal.save_chunk(chunk)
        self._send_chunk(chunk, resend=False)

    def _send_chunk(self, chunk: Chunk, resend: bool) -> None:
        """resend: the chunk came from the journal, so an earlier sync never learned its outcome."""
        uncertain = [resend]

        def failed(f: Failure) -> None:
            if outcome_unknown(f):
                uncertain[0] = True

        try:
            resp = self.api.push(chunk.body, failed)
        except Failure as f:
            # RULE 11: drop the chunk only on an answer proving it was never applied.
            mismatch = f.status == 409 and f.code == "schema_mismatch"
            proven = f.kind == "http" and not retryable(f) and (
                mismatch or f.status in REFUSED_BY_BODY or (f.status in REFUSED_THIS_ATTEMPT and not uncertain[0]))
            if not proven:
                if f.status == 409 and f.code == "project_closed":
                    raise ProjectClosed() from f      # RULE 18, RULE 11: kept, it may have landed earlier
                raise Stop(f)                         # the journal keeps it for the next cycle
            self.journal.clear_chunk()
            if mismatch:
                raise SchemaMismatch() from f
            if f.status == 409 and f.code == "project_closed":
                raise ProjectClosed() from f          # RULE 18: its rows stay pending for a reopen
            raise Stop(f)
        results = resp.get("results") or []
        # RULE 15: every change accounted for by a known status, or the outcome is unknown
        answered = {(r.get("table"), r.get("uuid")) for r in results if r.get("status") in RESULT_STATUSES}
        for c in chunk.body["changes"]:
            if (c["table"], c["uuid"]) not in answered:
                raise client_stop("bad_response", f"no result for {c['table']} {c['uuid']}")
        rejected = [{"key": chunk.key, "table": r.get("table"), "uuid": r.get("uuid"), "detail": r.get("detail", "")}
                    for r in results if r.get("status") == "rejected"]
        if rejected:
            self.journal.add_rejected(rejected)       # RULE 14: recorded before it is cleared
        self._mark_synced(chunk.members)
        self.journal.clear_chunk()
        res = self.result
        res.pushed += len(chunk.members)
        if resp.get("replayed"):
            res.replayed += 1
        for r in results:
            s = r.get("status")
            if s == "applied":
                res.applied += 1
            elif s == "merged":
                res.merged += 1
                self._repull = True
            elif s == "conflict":
                res.conflicts += 1
                self._repull = True
            elif s == "ignored":
                res.ignored += 1
            elif s == "rejected":
                res.rejected += 1
                self._repull = True

    def _mark_synced(self, members: list) -> None:
        self.db.execute("BEGIN")
        try:
            for table, uuid, max_seq in members:                                      # RULE 7: by seq
                self.db.execute(SQL.state["mark_synced"], (table, uuid, max_seq))
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    # -- schema update --------------------------------------------------------

    def _keep_device_view(self, t: Table, inserts: list) -> None:
        """RULE 22: before the layer settings are replaced, carry this device's own view of each
        layer (DEVICE_VIEW_KEYS in the JSON column) into the released rows, in place."""
        jc = SQL.device_view["json_column"]
        key = next((c for c in ("tableName", "table_name") if c in t.types), None)
        if key is None or jc not in t.types:
            return
        device = {}
        for layer, text in self.db.execute(f"SELECT {q(key)}, {q(jc)} FROM {q(t.name)}"):  # nosec B608  # names from the file, quoted by q()
            if isinstance(layer, str) and layer not in device:
                device[layer] = text
        slots = [(use.index(key) if key in use else None, use.index(jc) if jc in use else None) for use, _ in inserts]
        released = [(vals[k] if k is not None else None, vals[j] if j is not None else None)
                    for (use, vals), (k, j) in zip(inserts, slots)]
        for (use, vals), (k, j), text in zip(inserts, slots, keep_device_view(device, released)):
            if j is not None:
                vals[j] = text

    def _update_schema(self, project: Optional[dict] = None) -> None:
        """RULE 13: the release delta, the definitions and the lock in one transaction."""
        self._schema_updated = True
        lock = self._lock()
        if project is None:
            project = self.api.project()
        target = int(project.get("release_version", 0))
        if target <= int(lock[2]):
            raise client_stop("reprovision_required")
        delta = self.api.schema_delta(int(lock[2]), target)
        if delta.get("refused"):
            raise client_stop("reprovision_required")
        for stmt in delta.get("ddl") or []:
            if not ddl_allowed(stmt):
                raise client_stop("reprovision_required", f"a release statement of an unexpected shape: {stmt[:80]}")
        # RULE 21: a removed layer is dropped with the client's own statements, never DDL
        # from the wire, and only a collected layer can be.
        dropped = [t for t in (delta.get("dropped_tables") or [])]
        if any(not isinstance(t, str) or SQL.role_of(t) != "collected" for t in dropped):
            raise client_stop("reprovision_required", "a release removes a table that is not a collected layer")
        db = self.db
        gone = [p for p in db.execute(SQL.state["pending"], (-1,)).fetchall() if p[0] in dropped] if dropped else []
        if gone:
            # RULE 21, RULE 14: this device's unsent changes to a removed layer are recorded as
            # refused before they are cleared, never sent.
            self.journal.add_rejected([{"key": "", "table": p[0], "uuid": p[1], "detail": "the layer was removed from the project"}
                                       for p in gone])
            self.result.rejected += len(gone)
        db.execute("BEGIN")
        try:
            db.execute('UPDATE "mapit_changelog_state" SET "enabled" = 0 WHERE "id" = 1')
            for name in dropped:
                drop_layer(db, name)
            for p in gone:
                db.execute(SQL.state["mark_synced"], (p[0], p[1], p[4]))
            for stmt in delta.get("ddl") or []:
                try:
                    db.execute(stmt)
                except sqlite3.Error as e:
                    raise client_stop("reprovision_required", f"a release statement failed: {e}") from e
            install_extension(db)
            for d in delta.get("definitions") or []:
                name = d["table"]
                t = table_info(db, name)
                if SQL.role_of(name) != "definition" or t is None:
                    raise client_stop("reprovision_required")
                cols = list(d.get("columns") or [])
                if any(c not in t.types for c in cols):
                    raise client_stop("reprovision_required")
                inserts = []
                for row in d.get("rows") or []:
                    use = [c for c in cols if c in row] or [c for c in row if c in t.types]
                    try:
                        vals = [decode_value(t.types[c], row.get(c)) for c in use]
                    except ValueError as e:
                        raise client_stop("bad_value", str(e)) from e
                    inserts.append((use, vals))
                if name == SQL.device_view["table"]:
                    self._keep_device_view(t, inserts)
                db.execute(f"DELETE FROM {q(name)}")  # nosec B608  # names from the file, quoted by q(); values bound
                for use, vals in inserts:
                    db.execute(f"INSERT INTO {q(name)} ({', '.join(q(c) for c in use)}) VALUES ({', '.join('?' for _ in use)})", vals)  # nosec B608  # names from the file, quoted by q(); values bound
            db.execute('UPDATE "mapit_changelog_state" SET "enabled" = 1 WHERE "id" = 1')
            changed = db.execute(SQL.lock["update"], (int(delta["release_version"]), delta["schema_hash"], self.project_id)).rowcount
            if changed != 1:
                raise client_stop("lock_update_refused")
            db.execute("COMMIT")
        except BaseException:
            db.execute("ROLLBACK")
            raise
        self.result.schema_updated = True
