"""The sync engine's transport over net.py, its cancellable sleep, and its outcome.

client.py asks for one request at a time, by a path relative to the sync service:
request(method, path, body). The adapter takes exactly the three reads a
receive-only pull makes, each mapped onto a route of net.py, which checks it
again parameter by parameter:

    GET /v1/projects/{id}                                 --> "project"
    GET /v1/projects/{id}/pull?since=..&limit=..&install_id=..[&cursor_version=..&cursor_uuid=..[&cursor_table=..]]
                                                          --> "pull"
    GET /v1/projects/{id}/schema-delta?from=..&to=..      --> "schema_delta"

Anything else, a push above all, raises NotAllowed before net.py is asked
(docs/phase-2.md section 4.1). The project and the install in a path must be
this pull's own.

What net.py reports becomes what the engine expects: no answer (offline, a
timeout, a body that broke off) is client.NetworkError, which it retries; the
person's Cancel is Cancelled, never a network failure (A2); a certificate error
or a redirect is net.py's own error, which ends the pull. The engine runs in a
QgsTask, so the request blocks there (net.send), never on the main thread.
"""

import json
import re
import time

from .. import net
from . import client

# A Retry-After longer than this is waited no longer: Cancel stops any wait, and a
# person pressing Get the latest should not sit through an hour a server asked for.
MAX_WAIT = 60.0
_NAP = 0.1

_PATH = re.compile(r"/v1/projects/(?P<project>[^/?#]+)(?P<rest>/pull|/schema-delta)?(?:\?(?P<query>[^#]*))?")
_QUERY_NAMES = {
    "project": (),
    "pull": ("since", "limit", "install_id", "cursor_version", "cursor_uuid", "cursor_table"),
    "schema_delta": ("from", "to"),
}


class Cancelled(Exception):
    """The person pressed Cancel. Never a network failure, which the engine would retry (A2)."""


_PERCENT = re.compile(rb"%([0-9A-Fa-f]{2})")


def _unpercent(value):
    """A query value with its %XX escapes decoded as UTF-8. By hand: urllib stays in net.py."""
    return _PERCENT.sub(lambda m: bytes([int(m.group(1), 16)]), value.encode("utf-8")).decode("utf-8", "replace")


class NotAllowed(Exception):
    """The engine asked for a request a receive-only pull never makes."""


def route_for(method, path, body, project_id, install_id):
    """The route and query for one of the engine's requests, or NotAllowed."""
    if method != "GET" or body is not None:
        raise NotAllowed(f"{method} {path}: a pull only reads")
    match = _PATH.fullmatch(path or "")
    if match is None:
        raise NotAllowed(f"{method} {path}: not a request a pull makes")
    if match.group("project") != project_id:
        raise NotAllowed(f"{path}: another project's path")
    route = {None: "project", "/pull": "pull", "/schema-delta": "schema_delta"}[match.group("rest")]
    query = {}
    raw = match.group("query")
    for part in raw.split("&") if raw is not None else ():
        name, equals, value = part.partition("=")
        if not equals or name in query or name not in _QUERY_NAMES[route]:
            raise NotAllowed(f"{path}: an unexpected query")
        # client.py percent-encodes a value that needs it (a table name); net.py checks
        # the value itself and encodes it again.
        query[name] = _unpercent(value)
    if route == "pull" and query.get("install_id") != install_id:
        raise NotAllowed(f"{path}: another install's pull")
    return route, query


class Transport:
    """client.Transport over net.py, for one pull of one project by this install."""

    def __init__(self, project_id, install_id, access, *, host_set=net.PRODUCTION, sync_origin=None,
                 feedback=None, send=net.send, environ=None):
        self.project_id = project_id
        self.install_id = install_id
        self.access = access
        self.host_set = host_set
        self.sync_origin = sync_origin
        self.feedback = feedback
        self.send = send
        self.environ = environ
        self.routes = []  # every route asked for, in order, for the log and the tests
        self.refusal_words = None  # the service's own words ({error}) in its last refusal, for the person

    def request(self, method, path, body):
        route, query = route_for(method, path, body, self.project_id, self.install_id)
        prepared = net.prepare(
            route, host_set=self.host_set, params={"project_id": self.project_id}, query=query,
            sync_origin=self.sync_origin, bearer=self.access, install_id=self.install_id,
            environ=self.environ,
        )
        if self.feedback is not None and self.feedback.isCanceled():
            raise Cancelled()
        self.routes.append(route)
        try:
            result = self.send(prepared, self.feedback)
        except net.NetError as error:
            if error.kind == net.CANCELLED:
                raise Cancelled() from error
            if error.kind in (net.OFFLINE, net.TIMEOUT, net.INCOMPLETE):
                raise client.NetworkError(error.kind) from error
            raise
        self.refusal_words = _refusal_words(result) if result.status >= 400 else None
        # net.py lower-cases header names; the engine reads Retry-After by its own spelling.
        headers = {}
        if "retry-after" in result.headers:
            headers["Retry-After"] = result.headers["retry-after"]
        return client.Response(result.status, headers, result.body)


def _refusal_words(result):
    """The sync service's sentence for the person in a refusal, {error: <text>, code}, or None.

    The engine keeps only the code in its result; the words go to the screen (qgis_writes_off,
    licence_required and device_not_registered are shown as the service says them)."""
    try:
        data = json.loads(result.body)
    except (TypeError, ValueError):
        return None
    text = data.get("error") if isinstance(data, dict) else None
    return text if isinstance(text, str) and text.strip() else None


def sleeper(feedback=None, clock=time.monotonic, nap=time.sleep):
    """The engine's sleep: waits up to MAX_WAIT seconds, and Cancel ends it at once (A2)."""

    def sleep(seconds):
        deadline = clock() + min(max(float(seconds), 0.0), MAX_WAIT)
        while True:
            if feedback is not None and feedback.isCanceled():
                raise Cancelled()
            left = deadline - clock()
            if left <= 0:
                return
            nap(min(left, _NAP))

    return sleep


def no_chunk():
    """The engine's new_id: a pull never makes a push chunk, so it is never called."""
    raise NotAllowed("a pull never makes a push chunk")


# Rows a pull page asks for: the service's ceiling, not the phones' 200. Each page is a round
# trip, and a desktop receives whole colleagues' pushes at once (2026-10-07: 20,000 polygons were
# 90 pages of 200, about a minute). Each page is still its own transaction beside QGIS's readers.
PULL_PAGE_ROWS = client.PULL_LIMIT_MAX


def engine(db, project_id, install_id, access, *, feedback=None, **transport):
    """A SyncEngine over this adapter, for SyncEngine.pull() only."""
    return client.SyncEngine(
        db, Transport(project_id, install_id, access, feedback=feedback, **transport), client.MemoryJournal(),
        project_id=project_id, install_id=install_id, new_id=no_chunk, sleep=sleeper(feedback),
        pull_limit=PULL_PAGE_ROWS,
    )
