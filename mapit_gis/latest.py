"""Get the latest on a view copy (docs/phase-2.md 4.2; D38, D44 to D49, A1 to A3).

    pressed, never by itself (D44)
        |
    the newest recorded copy of the project, by path (D46)      none: nothing to do
        |  damaged (copies.check_file, phase-3.md D11) --> Download again, before any request
        |  local changes (A1) --> refused before any request, Download again offered (D47)
        v
    register again ---409---> the portal's words; the person stays signed in
        v
    the file's own lock (another QGIS window, recovery)          held: busy
        v
    writable for the length of the pull only; QGIS's maps paused (D49)
        v
    in a task: plain sqlite3, isolation_level None, a busy timeout (D13)
               the check again, on this connection (phase-3.md D11) --> refused before a write
               GDAL R-tree triggers --> refused before a write
               SyncEngine.pull() through sync/adapter.py: reads only (D40)
        v
    on the main thread, whatever happened: read-only again, the lock let go
        |  a 401: renew once, and pull again from the file's watermark (A3)
        v
    the record brought up to the file (A1); a layer whose table a release removed taken out
    of the project, the copy's layers reloaded in place and a layer added for each new
    table (D45), a retired layer named so; the maps redrawn; the outcome, naming any
    layer removed

A page commits whole or not at all, so a pull that stops leaves the copy at its last
whole page; recover() at the dock's opening locks again a copy a crash left writable.
The job sits in download.py's Downloads list beside the downloads, one job per project
of either kind (D38), so sign-out cancels it too.
"""

import hashlib
import os
import sqlite3
import stat
from dataclasses import dataclass

from . import copies as _copies
from . import net
from .cloud import session as _session
from .download import CANCELLED, CURRENT, EXPIRED, REFUSED, SERVICE, UNREACHABLE, WRITE_FAILED, Outcome
from .sync import adapter

LATEST = "latest"  # rows or a release arrived: `code` holds the release when one did
NO_COPY = "no_copy"  # no recorded copy of this project is on this computer
LOCAL_CHANGES = "local_changes"  # refused before any request (D47)
NOT_PULLABLE = "not_pullable"  # this copy can no longer be brought up to date: Download again
FAILED = "failed"  # anything else: "Something went wrong"
COPY_IN_USE = "copy_in_use"  # another QGIS window holds this copy's lock

BUSY_TIMEOUT = 30.0  # seconds SQLite waits for QGIS's readers before a page gives up (S8)

# A pull refused because the copy is below the sync service's deletion-marker floor.
BEHIND_FLOOR = "behind_floor"

# The engine's stops after which only a fresh download helps (phase-2.md 4.4).
_DOWNLOAD_AGAIN = {
    "reprovision_required", "extension_damaged", "identity_lost", "not_a_cloud_project", "wrong_project",
    "draft_file", "state_row_missing", "schema_unresolved", "lock_update_refused", "schema_mismatch_unresolved",
}


# --- in the task ------------------------------------------------------------------------------


@dataclass
class Run:
    """What one pull did, read in the task and handed to the main thread."""

    error: dict | None = None  # the engine's error (SyncResult.error)
    message: str | None = None  # the service's own words with that error, when it gave any
    pulled: int = 0
    schema_updated: bool = False
    problem: str | None = None  # ours: CANCELLED, NOT_PULLABLE, UNREACHABLE, WRITE_FAILED, FAILED
    watermark: int | None = None
    release: int | None = None
    schema_hash: str | None = None
    layers: tuple = ()
    removed: tuple = ()  # feature tables the file held before the pull and not after (a release's removal)


def has_rtree_triggers(db):
    """GDAL's spatial index triggers, which the sync service's SQLite lacks (D13)."""
    return db.execute("SELECT 1 FROM sqlite_master WHERE type = 'trigger' AND name LIKE 'rtree%' LIMIT 1").fetchone() is not None


def _feature_tables(db):
    """The copy's layers, as Open adds them; None when the file could not be read."""
    try:
        names = db.execute("SELECT \"table_name\" FROM \"gpkg_contents\" WHERE \"data_type\" = 'features' ORDER BY \"table_name\"")
        return tuple(t for (t,) in names if not t.lower().startswith(_copies.INTERNAL_PREFIXES))
    except sqlite3.Error:
        return None


def _read_state(db, run, before=None):
    try:
        row = db.execute('SELECT "watermark" FROM "mapit_changelog_state" WHERE "id" = 1').fetchone()
        run.watermark = int(row[0]) if row else None
        lock = db.execute('SELECT "release_version", "schema_hash" FROM "mapit_project" LIMIT 1').fetchone()
        if lock:
            run.release, run.schema_hash = int(lock[0]), lock[1]
    except (sqlite3.Error, TypeError, ValueError):
        pass
    after = _feature_tables(db)
    if after is not None:
        run.layers = after
        if before is not None:  # only when both reads answered: a failed read never removes a layer
            run.removed = tuple(t for t in before if t not in after)


def pull_in_task(path, project_id, install_id, access, host_set, sync_origin, feedback, timeout=BUSY_TIMEOUT, send=None):
    """One receive-only pull of the file at path. Runs in a QgsTask, never on the main thread."""
    run = Run()
    try:
        db = sqlite3.connect(path, isolation_level=None, timeout=timeout)
    except sqlite3.Error:
        run.problem = WRITE_FAILED
        return run
    before = _feature_tables(db)
    try:
        if _copies.check(db) or has_rtree_triggers(db):
            # Damage the engine would miss, checked again on the pull's own connection so nothing
            # lands between the check and the write (phase-3.md D11), or GDAL's R-tree (D13).
            run.problem = NOT_PULLABLE
            return run
        transport = {"host_set": host_set, "sync_origin": sync_origin}
        if send is not None:
            transport["send"] = send
        engine = adapter.engine(db, project_id, install_id, access, feedback=feedback, **transport)
        result = engine.pull()
        run.error, run.pulled, run.schema_updated = result.error, result.pulled, result.schema_updated
        if run.error is not None:
            run.message = getattr(getattr(engine.api, "t", None), "refusal_words", None)
    except adapter.Cancelled:
        run.problem = CANCELLED
    except net.NetError:  # a certificate error or a redirect: never retried
        run.problem = UNREACHABLE
    except sqlite3.Error:  # the file could not be written; the page rolled back
        run.problem = WRITE_FAILED
    except Exception:  # noqa: BLE001 (a malformed page, or the adapter refusing a request: say so, never crash QGIS)
        run.problem = FAILED
    finally:
        _read_state(db, run, before)
        db.close()
    return run


# --- QGIS ------------------------------------------------------------------------------------------


def pause_map(paused):
    """Every map canvas stops drawing while a pull writes, then redraws (D49, spike S8)."""
    from qgis.utils import iface

    if iface is None:
        return
    for canvas in iface.mapCanvases():
        if paused:
            canvas.freeze(True)
            canvas.stopRendering()
        else:
            canvas.freeze(False)
            canvas.refresh()


def refresh_layers(path, names, title, removed=()):
    """The copy's open layers reloaded in place, style kept; a new table added beside them (D45).

    A layer whose table a release removed (structure-editor-plan.md, contract 5) is taken out
    of the project first, so no layer is left pointing at a table that is gone; a retired
    layer (contract 4) is named so. Returns the layers added."""
    from qgis.core import QgsProject, QgsProviderRegistry, QgsVectorLayer

    from .download import layer_title

    project = QgsProject.instance()
    target = os.path.normcase(os.path.abspath(path))
    gone = set(removed)
    mine, have, dropped = [], set(), []
    for layer in project.mapLayers().values():
        if not isinstance(layer, QgsVectorLayer) or layer.providerType() != "ogr":
            continue
        parts = QgsProviderRegistry.instance().decodeUri("ogr", layer.source())
        if os.path.normcase(os.path.abspath(parts.get("path") or "")) != target:
            continue
        table = parts.get("layerName") or ""
        if table in gone:
            dropped.append(layer.id())
            continue
        mine.append((layer, table))
        have.add(table)
    group = None
    if mine or dropped:
        first = mine[0][0].id() if mine else dropped[0]
        node = project.layerTreeRoot().findLayer(first)
        group = node.parent() if node is not None else project.layerTreeRoot()
    if dropped:
        project.removeMapLayers(dropped)
    retired = _copies.retired_layers(path)
    for layer, table in mine:
        layer.reload()  # brings in a new field; dataProvider().reloadData() does not (S8)
        if layer.name() in (table, layer_title(table, True)):  # the plugin's own name, never the person's
            layer.setName(layer_title(table, table in retired))
        layer.triggerRepaint()
    if not mine:
        return []  # the copy is not open here; Open adds every layer
    added = []
    for name in names:
        if name in have or "|" in name:
            continue
        layer = QgsVectorLayer(f"{path}|layername={name}", layer_title(name, name in retired), "ogr")
        if not layer.isValid():
            continue
        layer.setReadOnly(True)
        project.addMapLayer(layer, False)
        group.addLayer(layer)
        added.append(layer)
    return added


class CopyLock:
    """One pull of a file at a time, across QGIS windows on this profile (plan 9.3).

    A QLockFile beside the copies record, named for the file. Stale time 0, as the
    session's: only a lock whose holder process is gone is taken over.
    """

    def __init__(self, folder, path):
        from qgis.PyQt.QtCore import QLockFile

        os.makedirs(folder, exist_ok=True)
        name = hashlib.sha256(os.path.normcase(os.path.abspath(path)).encode("utf-8")).hexdigest()[:24]
        self._path = os.path.join(folder, f"copy-{name}.lock")
        self._lock = QLockFile(self._path)
        self._lock.setStaleLockTime(0)
        self.left_behind = False

    def try_lock(self):
        # A lock file still there when the lock is free was left by a holder that died: a
        # pull interrupted mid-way (recover() reads this).
        self.left_behind = os.path.exists(self._path)
        return self._lock.tryLock(0)

    def unlock(self):
        self._lock.unlock()


def make_writable(path):
    os.chmod(path, os.stat(path).st_mode | stat.S_IWUSR)


def recover(copies, lock_for):
    """At the dock's opening: a recorded copy left writable (a crash mid-pull, or a flag cleared
    by hand) is opened once for writing, so SQLite rolls back any hot journal, and locked again.
    The record is brought up to the file when a pull moved its watermark, or when the pull's
    lock was left behind: a pull that died before its commit can still have grown the file,
    and that is not a local change (A1). A flag cleared by hand leaves no lock, so its changes
    stay changes. Skips a copy another window holds. Returns the paths it locked again."""
    locked = []
    for copy in copies.all():
        if not os.path.exists(copy.path):
            continue
        lock = lock_for(copy.path)
        if not lock.try_lock():
            continue
        interrupted = bool(getattr(lock, "left_behind", False))
        try:
            if not _copies.is_read_only(copy.path):
                try:
                    db = sqlite3.connect(copy.path, timeout=BUSY_TIMEOUT)
                    db.execute("SELECT count(*) FROM sqlite_master").fetchone()
                    db.close()
                except sqlite3.Error:
                    pass
                _copies.mark_read_only(copy.path)
                locked.append(copy.path)
            _bring_record_up(copies, copy, interrupted)
        except OSError:
            pass
        finally:
            lock.unlock()
    return locked


def _bring_record_up(copies, copy, interrupted):
    if _copies.changelog_seq(copy.path) > copy.changelog_seq:
        return  # edited: left to has_local_changes
    held = _copies.watermark(copy.path)
    moved = held is not None and copy.head_version is not None and held > copy.head_version
    if not moved and not interrupted:
        return
    size, mtime = _copies.describe_file(copy.path)
    copies.update(copy.path, held if moved else copy.head_version, copy.schema_hash, size, mtime, copy.changelog_seq)


# --- the job, on the main thread ------------------------------------------------------------------


class PullJob:
    kind = "pull"

    def __init__(self, owner, project, on_done):
        self.owner = owner
        self.session = owner.session
        self.project = project
        self.on_done = on_done
        self.copy = None
        self.lock = None
        self.feedback = None
        self.paused = False
        self.cancelled = False
        self.done = False

    def begin(self):
        found = [c for c in self.owner.copies.for_project(self.session.host_set.name, self.project.id)
                 if os.path.exists(c.path)]
        if not found:
            self._finish(Outcome(NO_COPY))
            return
        self.copy = found[-1]  # the newest, by its path, captured now (D46)
        if _copies.check_file(self.copy.path):
            # First, before the local-change test (GDAL's damage moves the file's size and time
            # too) and before any request: a damaged copy is answered with Download again (D11).
            self._finish(Outcome(NOT_PULLABLE))
            return
        if _copies.has_local_changes(self.copy):
            self._finish(Outcome(LOCAL_CHANGES, path=self.copy.path))  # D47
            return
        self.session.register(self._registered)

    def _registered(self, outcome):
        if self._stopped():
            return
        if outcome.kind == _session.REFUSED:
            self._finish(Outcome(REFUSED, message=outcome.message))
        elif outcome.kind == _session.EXPIRED:
            self._finish(Outcome(EXPIRED))
        else:  # any other failure: the service's own device check decides, as for a download
            self._start(retried=False)

    def _start(self, retried):
        def with_access(outcome, access):
            if self._stopped():
                return
            if outcome.kind != _session.OK:
                self._finish(Outcome(EXPIRED if outcome.kind == _session.EXPIRED else UNREACHABLE))
                return
            self.lock = self.owner.lock_for(self.copy.path)
            if not self.lock.try_lock():
                self.lock = None
                self._finish(Outcome(COPY_IN_USE))
                return
            try:
                make_writable(self.copy.path)
            except OSError:
                self._let_go()
                self._finish(Outcome(WRITE_FAILED, path=os.path.dirname(self.copy.path)))
                return
            self.owner.pause_map(True)
            self.paused = True
            self.feedback = self.owner.feedback()
            path, pid = self.copy.path, self.project.id
            install, host_set = self.session.install_id, self.session.host_set
            origin = self.session.config.current.sync_origin
            feedback, send = self.feedback, self.owner.send
            self.owner.runner.run(
                "Mapit GIS Cloud: get the latest",
                lambda: pull_in_task(path, pid, install, access, host_set, origin, feedback, send=send),
                lambda run, error: self._pulled(run, error, retried),
            )

        self.session.with_access(with_access)

    def _pulled(self, run, error, retried):
        if error is not None or run is None:
            run = Run(problem=FAILED)
        self._let_go()  # read-only again and the lock let go, whatever happened
        self._update_record(run)
        if run.problem is None and _is_401(run.error) and not retried and not self.cancelled:
            self._resume()
            self.session.refresh(lambda o: self._start(retried=True) if o.kind == _session.OK
                                 else self._finish(Outcome(EXPIRED if o.kind == _session.EXPIRED else UNREACHABLE)))
            return
        if (run.pulled or run.schema_updated or run.removed
                or (run.watermark is not None and run.watermark != self.copy.head_version)):
            self.owner.refresh_layers(self.copy.path, run.layers, self.copy.title, run.removed)
        self._resume()
        self._finish(self._outcome(run))

    def _outcome(self, run):
        if self.cancelled or run.problem == CANCELLED:
            return Outcome(CANCELLED)
        if run.problem is not None:
            return Outcome(run.problem, path=os.path.dirname(self.copy.path) if run.problem == WRITE_FAILED else None)
        error = run.error
        if error is None:
            if run.pulled == 0 and not run.schema_updated:
                return Outcome(CURRENT, path=self.copy.path)
            return Outcome(LATEST, path=self.copy.path, code=str(run.release) if run.schema_updated else None,
                           removed=run.removed)
        if error.get("kind") == "network":
            return Outcome(UNREACHABLE)
        if error.get("kind") == "http":
            if error.get("status") == 401:
                return Outcome(EXPIRED)
            if error.get("status") == 409 and error.get("code") == BEHIND_FLOOR:
                # The sync service's deletion-marker floor (F18, 2026-11-24): this copy has been
                # away too long for a pull. A view copy holds no work of its own, so only a fresh
                # download helps, which Download again is.
                return Outcome(NOT_PULLABLE)
            return Outcome(SERVICE, code=error.get("code") or str(error.get("status")), message=run.message)
        if error.get("code") in _DOWNLOAD_AGAIN:
            return Outcome(NOT_PULLABLE)
        return Outcome(FAILED)

    def _update_record(self, run):
        if run.watermark is None or not os.path.exists(self.copy.path):
            return
        try:
            size, mtime = _copies.describe_file(self.copy.path)
            self.owner.copies.update(
                self.copy.path, run.watermark, run.schema_hash or self.copy.schema_hash, size, mtime,
                _copies.changelog_seq(self.copy.path),
            )
        except (OSError, sqlite3.Error):
            pass

    def _let_go(self):
        try:
            _copies.mark_read_only(self.copy.path)
        except OSError:
            pass
        if self.lock is not None:
            self.lock.unlock()
            self.lock = None

    def _resume(self):
        if self.paused:
            self.paused = False
            self.owner.pause_map(False)

    def _stopped(self):
        if self.cancelled:
            self._finish(Outcome(CANCELLED))
            return True
        return False

    def _finish(self, outcome):
        if self.done:
            return
        self.done = True
        self.owner._finished(self)
        self.on_done(outcome)

    def cancel(self):
        """Stop at the next request or wait; the copy stays at its last whole page."""
        self.cancelled = True
        if self.feedback is not None:
            self.feedback.cancel()  # _pulled restores the flag and reports CANCELLED
        elif self.lock is None:
            self._finish(Outcome(CANCELLED))  # still registering


def _is_401(error):
    return bool(error) and error.get("kind") == "http" and error.get("status") == 401
