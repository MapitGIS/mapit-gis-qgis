"""The view-copy download (phase-1.md 3.5; D4, D11, D17, C5 to C8; spike S4).

    (Download again: GET /v1/projects/{id}; the same head version --> "already the latest")
        |
    register again ---409---> the portal's words; the person stays signed in
        |
    GET /v1/projects/{id}/download   net.start, Accept-Encoding gzip, streamed
        |  X-Mapit-File-Length: digits, 1 byte to 1 GB        else refused before a byte is written
        v
    <name> (view, <id>).gpkg.part    created new and exclusively
        |  unzipped here as it arrives; stopped the moment it passes the length
        v
    finished: the gzip stream ended, nothing after it, exactly the length     else incomplete
        v
    check, in a task: the release lock names this project and organisation; quick_check ok
        v
    keep, on the main thread, in this order: rename (never replacing), record,
    read-only on disk, layers added read-only

Anything that stops it removes the .part. One job per project at a time, a download
or a Get the latest (latest.py, D38); sign-out cancels every job in progress.
"""

import json
import os
import re
import zlib
from dataclasses import dataclass

from . import copies as _copies
from . import net
from .cloud import session as _session
from .ui import strings
from .ui.strings import say

MAX_LENGTH = 1024**3  # the 1 GB cap (CLAUDE.md): a longer answer is refused before writing
_DIGITS = re.compile(r"[0-9]{1,12}")

KEPT = "kept"
CURRENT = "current"  # Download again: already the latest (D11)
REFUSED = "refused"  # the portal's 409 at registration: `message` holds its words
SERVICE = "service"  # the sync service said no: `code` and `message` hold its answer
INCOMPLETE = "incomplete"
NOT_A_COPY = "not_a_copy"
WRITE_FAILED = "write_failed"
CANCELLED = "cancelled"
UNREACHABLE = "unreachable"
EXPIRED = "expired"
BUSY = "busy"  # this project is already downloading
NO_FOLDER = "no_folder"  # the person did not choose a folder


@dataclass(frozen=True)
class Outcome:
    kind: str
    path: str | None = None
    code: str | None = None
    message: str | None = None
    kept_old: str | None = None  # Download again: the older copy that holds local changes
    removed: tuple = ()  # Get the latest: the layers a release removed from the project


class _TooLong(Exception):
    pass


class Unzipper:
    """gzip, unzipped as it arrives, never past `length` bytes out (C5)."""

    def __init__(self, length):
        self.length = length
        self.written = 0
        self.trailing = False
        self._z = zlib.decompressobj(16 + zlib.MAX_WBITS)

    def feed(self, data, write):
        if self._z.eof:
            self.trailing = self.trailing or bool(data)
            return
        chunk = data
        while chunk:
            out = self._z.decompress(chunk, self.length - self.written + 1)
            self.written += len(out)
            if self.written > self.length:
                raise _TooLong()
            if out:
                write(out)
            if self._z.eof:
                self.trailing = self.trailing or bool(self._z.unused_data)
                return
            chunk = self._z.unconsumed_tail

    @property
    def whole(self):
        return self._z.eof and not self.trailing and self.written == self.length


def read_length(headers):
    """X-Mapit-File-Length, or None when missing, malformed, zero, negative or over the cap."""
    value = (headers or {}).get("x-mapit-file-length", "")
    if not _DIGITS.fullmatch(value):
        return None
    length = int(value)
    return length if 0 < length <= MAX_LENGTH else None


def read_head_version(headers):
    value = (headers or {}).get("x-mapit-head-version", "")
    return int(value) if _DIGITS.fullmatch(value) else None


def service_error(result):
    """The sync service's refusal: {error: <text>, code} (api.go:110-113), read its own way."""
    try:
        data = json.loads(result.body)
    except (TypeError, ValueError):
        data = None
    if not isinstance(data, dict):
        return None, None
    code, text = data.get("code"), data.get("error")
    return (code if isinstance(code, str) else None), (text if isinstance(text, str) else None)


def layer_title(table, retired=False):
    """A layer is named for its table; a retired one says so (structure-editor-plan.md, contract 4)."""
    return say(strings.RETIRED_LAYER, table) if retired else table


def add_layers(path, names, title):
    """Add a copy's layers to the open QGIS project, read-only, in a group named for it."""
    from qgis.core import QgsProject, QgsVectorLayer

    project = QgsProject.instance()
    group = project.layerTreeRoot().insertGroup(0, title)
    retired = _copies.retired_layers(path)
    added = []
    for name in names:
        if "|" in name:  # would break the data source; never a name the apps write
            continue
        layer = QgsVectorLayer(f"{path}|layername={name}", layer_title(name, name in retired), "ogr")
        if not layer.isValid():
            continue
        layer.setReadOnly(True)
        project.addMapLayer(layer, False)
        group.addLayer(layer)
        added.append(layer)
    return added


def _feedback():
    from qgis.core import QgsFeedback

    return QgsFeedback()


class Downloads:
    """Every job this dock started, a download or a Get the latest, one per project at a time (D38)."""

    def __init__(self, session, copies, runner, add=add_layers, start=None, feedback=_feedback,
                 pause_map=None, refresh_layers=None, lock_for=None, send=None):
        self.session = session
        self.copies = copies
        self.runner = runner
        self.add = add
        self.start = start or net.start
        self.feedback = feedback
        self._pause_map = pause_map
        self._refresh_layers = refresh_layers
        self._lock_for = lock_for
        self.send = send  # Get the latest's requests: net.send unless a test plays the service
        self.running = {}

    def get_latest(self, project, on_done):
        """Bring the newest copy of the project up to date (latest.py); on_done(Outcome)."""
        from .latest import PullJob

        if project.id in self.running:
            on_done(Outcome(BUSY))
            return None
        job = PullJob(self, project, on_done)
        self.running[project.id] = job
        job.begin()
        return job

    def pause_map(self, paused):
        from . import latest

        (self._pause_map or latest.pause_map)(paused)

    def refresh_layers(self, path, names, title, removed=()):
        from . import latest

        return (self._refresh_layers or latest.refresh_layers)(path, names, title, removed)

    def lock_for(self, path):
        """The file's own lock, beside the copies record."""
        if self._lock_for is not None:
            return self._lock_for(path)
        from .latest import CopyLock

        return CopyLock(os.path.join(os.path.dirname(self.copies.path), "locks"), path)

    def download(self, project, org_id, folder, on_progress, on_done, again=False):
        if project.id in self.running:
            on_done(Outcome(BUSY))
            return None
        job = _Job(self, project, org_id, folder, on_progress, on_done, again)
        self.running[project.id] = job
        job.begin()
        return job

    def cancel_all(self):
        for job in list(self.running.values()):
            job.cancel()

    def _finished(self, job):
        if self.running.get(job.project.id) is job:
            del self.running[job.project.id]


class _Job:
    def __init__(self, owner, project, org_id, folder, on_progress, on_done, again):
        self.owner = owner
        self.session = owner.session
        self.project = project
        self.org_id = org_id
        self.folder = folder
        self.on_progress = on_progress
        self.on_done = on_done
        self.again = again
        self.cancelled = False
        self.problem = None
        self.final = None
        self.file = None
        self.feedback = None
        self.unzip = None
        self.length = None
        self.head_version = None
        self.schema_hash = None
        self.kept_old = None
        self.done = False

    # --- the steps, in order ------------------------------------------------------------

    def begin(self):
        if self.again:
            self._check_version()
        else:
            self._register()

    def _newest(self):
        found = [c for c in self.owner.copies.for_project(self.session.host_set.name, self.project.id)
                 if os.path.exists(c.path)]
        return found[-1] if found else None

    def _check_version(self):
        newest = self._newest()
        if newest is None:
            self._register()
            return

        def answered(outcome):
            if self._stopped():
                return
            if outcome.kind != _session.OK:
                self._end_session_outcome(outcome)
                return
            result = outcome.result
            if not 200 <= result.status < 300:
                self._service(result)
                return
            try:
                head = json.loads(result.body).get("head_version")
            except (TypeError, ValueError, AttributeError):
                head = None
            if isinstance(head, int) and head == newest.head_version:
                self._finish(Outcome(CURRENT, path=newest.path))
                return
            if _copies.has_local_changes(newest):
                self.kept_old = newest.path
            self._register()

        self.session.call(self._sync_request("project"), answered, "Mapit GIS Cloud: which version")

    def _register(self):
        def registered(outcome):
            if self._stopped():
                return
            if outcome.kind == _session.REFUSED:
                self._finish(Outcome(REFUSED, message=outcome.message))
            elif outcome.kind == _session.EXPIRED:
                self._finish(Outcome(EXPIRED))
            else:
                # Any other failure: the service's own device check decides (phase-1.md 3.5).
                self._fetch(retried=False)

        self.session.register(registered)

    def _sync_request(self, route, access_given=None):
        def build(access):
            return net.prepare(
                route, host_set=self.session.host_set, params={"project_id": self.project.id},
                sync_origin=self.session.config.current.sync_origin, bearer=access_given or access,
                install_id=self.session.install_id,
            )

        return build

    def _fetch(self, retried):
        def with_access(outcome, access):
            if self._stopped():
                return
            if outcome.kind != _session.OK:
                self._end_session_outcome(outcome)
                return
            try:
                os.makedirs(self.folder, exist_ok=True)
                self.final = _copies.free_path(self.folder, self.project.title, self.project.id)
                self.file = _copies.create_part(self.final)
            except OSError:
                self._finish(Outcome(WRITE_FAILED, path=self.folder))
                return
            try:
                prepared = self._sync_request("download")(access)
            except net.Refused:
                self._remove_part()
                self._finish(Outcome(UNREACHABLE))
                return
            self.problem = None
            self.feedback = self.owner.feedback()
            self.owner.start(prepared, lambda o: self._arrived(o, retried), on_chunk=self._chunk,
                             feedback=self.feedback, on_head=self._head)

        self.session.with_access(with_access)

    def _head(self, _status, headers):
        self.length = read_length(headers)
        self.head_version = read_head_version(headers)
        hash_value = headers.get("x-mapit-schema-hash")
        self.schema_hash = hash_value if isinstance(hash_value, str) and len(hash_value) <= 128 else None
        if self.length is None:
            self._stop_with(INCOMPLETE)  # refused before a byte is written (C5)
            return
        self.unzip = Unzipper(self.length)

    def _chunk(self, data):
        if self.problem or self.unzip is None or self.file is None:
            return
        try:
            self.unzip.feed(data, self.file.write)
        except _TooLong:
            self._stop_with(INCOMPLETE)
            return
        except zlib.error:
            self._stop_with(INCOMPLETE)
            return
        except OSError:
            self._stop_with(WRITE_FAILED)
            return
        self.on_progress(self.unzip.written, self.length)

    def _stop_with(self, problem):
        self.problem = problem
        if self.feedback is not None:
            self.feedback.cancel()

    def _arrived(self, outcome, retried):
        if isinstance(outcome, net.Result) and 200 <= outcome.status < 300 and not self.problem:
            if self.unzip is None:  # an empty 2xx never streamed: read its headers now
                self._head(outcome.status, outcome.headers)
            if outcome.body and not self.problem:
                self._chunk(outcome.body)
        try:
            if self.file is not None:
                self.file.close()
        except OSError:
            self.problem = self.problem or WRITE_FAILED
        self.file = None
        if self.cancelled:
            self._remove_part()
            self._finish(Outcome(CANCELLED))
            return
        if isinstance(outcome, net.NetError):
            self._remove_part()
            kind = self.problem or {
                net.OFFLINE: UNREACHABLE, net.TIMEOUT: UNREACHABLE, net.CERTIFICATE: UNREACHABLE,
                net.CANCELLED: CANCELLED,
            }.get(outcome.kind, INCOMPLETE)
            self._finish(Outcome(kind, path=self.folder if kind == WRITE_FAILED else None))
            return
        if outcome.status == 401 and not retried:
            self._remove_part()
            self.session.refresh(lambda o: self._fetch(retried=True) if o.kind == _session.OK
                                 else self._end_session_outcome(o))
            return
        if not 200 <= outcome.status < 300:
            self._remove_part()
            self._service(outcome)
            return
        if self.problem or self.unzip is None or not self.unzip.whole:
            self._remove_part()
            kind = self.problem or INCOMPLETE
            self._finish(Outcome(kind, path=self.folder if kind == WRITE_FAILED else None))
            return
        part = self.final + _copies.PART_SUFFIX
        self.owner.runner.run(
            "Mapit GIS Cloud: check the copy",
            lambda: _copies.inspect(part, self.project.id, self.org_id),
            self._checked,
        )

    def _checked(self, found, error):
        if self.cancelled:
            self._remove_part()
            self._finish(Outcome(CANCELLED))
            return
        if error is not None or found is None or found.problem is not None:
            self._remove_part()
            self._finish(Outcome(NOT_A_COPY))
            return
        self._keep(found)

    def _keep(self, found):
        """On the main thread, in this order (C6): rename, record, read-only, layers."""
        part = self.final + _copies.PART_SUFFIX
        try:
            try:
                _copies.rename_no_replace(part, self.final)
            except FileExistsError:  # someone took the name meanwhile: the next free one
                self.final = _copies.free_path(self.folder, self.project.title, self.project.id)
                _copies.rename_no_replace(part, self.final)
            self.owner.copies.record(_copies.new_copy(
                self.final, self.session.host_set.name, self.project.id, self.org_id, self.head_version,
                self.schema_hash or found.schema_hash, found.changelog_seq, self.project.title,
            ))
            _copies.mark_read_only(self.final)
        except OSError:
            self._remove_part()
            self._finish(Outcome(WRITE_FAILED, path=self.folder))
            return
        self.owner.add(self.final, found.layers, self.project.title)
        self._finish(Outcome(KEPT, path=self.final, kept_old=self.kept_old))

    # --- endings ------------------------------------------------------------------------------

    def _service(self, result):
        code, text = service_error(result)
        if result.status == 401:
            self._finish(Outcome(EXPIRED))
            return
        self._finish(Outcome(SERVICE, code=code or str(result.status), message=text))

    def _end_session_outcome(self, outcome):
        if outcome.kind == _session.EXPIRED:
            self._finish(Outcome(EXPIRED))
        else:
            self._finish(Outcome(UNREACHABLE))

    def _remove_part(self):
        if self.file is not None:
            try:
                self.file.close()
            except OSError:
                pass
            self.file = None
        if self.final:
            try:
                os.remove(self.final + _copies.PART_SUFFIX)
            except FileNotFoundError:
                pass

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
        """Stop, remove the .part, report CANCELLED. Safe at any step."""
        self.cancelled = True
        if self.feedback is not None and self.file is not None:
            self.feedback.cancel()  # _arrived removes the .part and reports
        elif self.file is None and self.final is None:
            self._finish(Outcome(CANCELLED))  # still registering or checking the version
