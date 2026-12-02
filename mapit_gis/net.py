"""Every request the plugin makes, and the only place one can be made.

Rule 1 of the plan: the plugin can make only the calls its phase allows. A
request is named by its route, never by a URL, and passes these checks before
anything is sent (docs/phase-0.md section 5):

    route name --> in this phase's list?               no --> Refused
        |
        v
    host key --> the host set's origin                 production, or the local
        |        (gotrue and sync from app-config,     stack in a development
        |         checked as bare origins, D22, D29)   checkout only (D23)
        v
    path parameters --> each matches its pattern       no --> Refused
        |               and is percent-encoded
        v
    scheme --> HTTPS, or HTTP to loopback locally      no --> Refused
        |
        v
    QNetworkRequest: no redirect followed, no cache read or written, the
        |            key or token only on routes that carry them (D17, D21)
        v
    reply --> certificate error: aborted, whatever QGIS's dialog says (D24)
              3xx: refused, never followed
              no answer: offline, timeout or cancelled
              a 2xx whose body broke off: incomplete, never a Result

A test (tests/test_no_outbound.py) fails the build if any other module in the
package names a network class or a way round this one. Nothing here retries:
whether to try again is the caller's decision, and code requests never are (D7).

QgsBlockingNetworkRequest is deliberately not used: it forces the disk cache
on and follows redirects itself, on 3.44 and 4.2 alike (D21).
"""

import os
import re
from dataclasses import dataclass
from urllib.parse import quote, urlsplit

try:
    from . import _dev_stack
except ImportError:  # an installed plugin: the zip leaves the local stack out (D23)
    _dev_stack = None

# The phase this build of the plugin belongs to. Phase 0 allowed no route at all;
# phase 1 allows sign-in, the lists and the view-copy download; phase 2 adds the two
# reads of Get the latest; phase 2b (2.5, docs/phase-2b.md D52) adds the three reads of
# Cloud Content. Still nothing that sends project data (plan section 6).
PHASE_2B = 2.5
CURRENT_PHASE = PHASE_2B

PORTAL_ORIGIN = "https://cloud.mapitgis.com"
SYNC_ORIGIN = "https://sync.mapitgis.com"
OWN_DOMAIN = "mapitgis.com"

# The production Supabase project's host, accepted for GoTrue beside hosts under
# mapitgis.com (D22). Every Android build carries the same host, so it is no
# secret; the key to send there still comes only from app-config (O2, D32).
BUILTIN_GOTRUE_HOST = "fpxudherxtearrokoeiw.supabase.co"

STACK_VARIABLE = "MAPIT_STACK"

# The error kinds a caller can meet. A server's own answer, 4xx and 5xx
# included, is a Result, not an error: the caller reads its JSON message.
OFFLINE = "offline"
TIMEOUT = "timeout"
CANCELLED = "cancelled"
CERTIFICATE = "certificate"
REDIRECT = "redirect"
NOT_ALLOWED = "not_allowed"
# A 2xx answer whose body did not arrive whole: the connection dropped, or Qt 6
# refused to decompress it (spike S4 saw a 20 MB GeoPackage cut to 7 MB with
# status 200). Never handed back as a Result.
INCOMPLETE = "incomplete"
ERROR_KINDS = (OFFLINE, TIMEOUT, CANCELLED, CERTIFICATE, REDIRECT, NOT_ALLOWED, INCOMPLETE)


class NetError(Exception):
    def __init__(self, kind, detail=""):
        super().__init__(f"{kind}: {detail}" if detail else kind)
        self.kind = kind
        self.detail = detail


class Refused(NetError):
    """Raised before anything is sent: the request is not one the plugin may make."""

    def __init__(self, detail):
        super().__init__(NOT_ALLOWED, detail)


# --- Host sets ---------------------------------------------------------------


@dataclass(frozen=True)
class HostSet:
    name: str
    portal: str
    gotrue: str | None  # None: taken from app-config and checked (D22)
    sync: str
    local: bool


PRODUCTION = HostSet("production", PORTAL_ORIGIN, None, SYNC_ORIGIN, False)


def select_host_set(environ=None):
    """The host set to use, and a warning for QGIS's log when there is one."""
    environ = os.environ if environ is None else environ
    value = environ.get(STACK_VARIABLE, "").strip()
    if not value:
        return PRODUCTION, None
    if value == "local":
        if _dev_stack is None:
            return PRODUCTION, (
                f"{STACK_VARIABLE}=local is ignored: an installed plugin talks only "
                "to Mapit GIS Cloud."
            )
        local = HostSet("local", _dev_stack.PORTAL, _dev_stack.GOTRUE, _dev_stack.SYNC, True)
        return local, None
    return PRODUCTION, f"{STACK_VARIABLE}={value!r} is not recognised; using Mapit GIS Cloud."


def effective_phase(host_set, environ=None):
    """CURRENT_PHASE, unless a spike on the local stack raised it (Codex 2)."""
    if _dev_stack is None:
        return CURRENT_PHASE
    raised = _dev_stack.raised_phase(environ)
    if raised is None:
        return CURRENT_PHASE
    if not host_set.local:
        raise Refused("a raised phase is allowed only against the local stack")
    return raised


# --- Addresses from app-config (D22, D29) ------------------------------------

_HOST_CHARS = re.compile(r"[a-z0-9.-]+")
_IPV4 = re.compile(r"[0-9.]+")


def _origin_host(value):
    """The host of a bare HTTPS origin, or None if value is anything else.

    Bare means: https, no user part, port 443 or none, no path beyond "/", no
    query or fragment, and a plain DNS name (no IP address, no brackets, no
    characters Qt and Python might read differently).
    """
    if not isinstance(value, str):
        return None
    # No trimming: whitespace, control characters, non-ASCII and backslashes
    # are refused outright rather than cleaned up.
    if not value or any(ord(c) < 0x21 or ord(c) > 0x7E or c == "\\" for c in value):
        return None
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        return None
    if parts.scheme != "https" or "@" in parts.netloc:
        return None
    if port not in (None, 443):
        return None
    if parts.path not in ("", "/") or parts.query or parts.fragment or "?" in value or "#" in value:
        return None
    host = (parts.hostname or "").rstrip(".")
    if not host or not _HOST_CHARS.fullmatch(host) or _IPV4.fullmatch(host):
        return None
    return host


def _under_own_domain(host):
    return host == OWN_DOMAIN or host.endswith("." + OWN_DOMAIN)


def accept_gotrue_origin(value):
    """The GoTrue origin to use, or None: sign-in then waits for app-config."""
    host = _origin_host(value)
    if host is None:
        return None
    if _under_own_domain(host) or (BUILTIN_GOTRUE_HOST is not None and host == BUILTIN_GOTRUE_HOST):
        return f"https://{host}"
    return None


def accept_sync_origin(value):
    """The sync origin to use; anything refused keeps the built-in one, as the apps do."""
    host = _origin_host(value)
    if host is not None and _under_own_domain(host):
        return f"https://{host}"
    return SYNC_ORIGIN


# --- Routes -------------------------------------------------------------------

# What a route carries. Named without "key" or "token": the Plugin Repository's
# secret scanner blocks an upload on such a name holding a string, even a label.
PUBLISHABLE = "publishable"  # GoTrue's publishable key, in the apikey header
SESSION = "session"  # the access token, as a bearer credential
INSTALL = "install"  # this install's id, in X-Mapit-Install-Id (the sync service's device check)


@dataclass(frozen=True)
class Route:
    name: str
    method: str
    host: str  # "portal", "gotrue" or "sync"
    path: str  # a template; each {name} has a pattern in PARAMETER_PATTERNS
    carries: frozenset
    since: float  # the first phase allowed to call it (2.5 is phase 2b)
    query: str = ""  # fixed part of the query string
    query_params: tuple = ()  # named parameters allowed in the query, each with a pattern
    fixed_headers: tuple = ()  # ((name, value), ...) this route always sends


_UUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
_VERSION = r"0|[1-9][0-9]{0,17}"

# A parameter's pattern by its name, or by "route.name" where one route needs its own.
PARAMETER_PATTERNS = {
    "project_id": re.compile(_UUID),
    # /api/content paging: a page size, and the portal's opaque cursor (base64url).
    "limit": re.compile(r"[1-9][0-9]?|100"),
    "cursor": re.compile(r"[A-Za-z0-9_-]{1,200}={0,2}"),
    # The sync service's pull (geopackage-service docs/sync-protocol.md): versions are
    # digits, a page holds 1 to 1000 rows, and the install id is this install's own.
    "since": re.compile(_VERSION),
    "pull.limit": re.compile(r"[1-9][0-9]{0,2}|1000"),
    "install_id": re.compile(_UUID),
    "cursor_version": re.compile(_VERSION),
    "cursor_uuid": re.compile(_UUID),
    # The table a pull page ended in (geopackage-service, Fable review 3, L9): a
    # GeoPackage table name, any letter but a control character; quoted when sent.
    "cursor_table": re.compile(r"[^\x00-\x1f\x7f]{1,255}"),
    # A release delta, between two release numbers.
    "from": re.compile(_VERSION),
    "to": re.compile(_VERSION),
    # Cloud Content (phase 2b): a content item's id, and a WFS collection's name, which
    # is a GeoPackage table name: no control characters, nothing that ends or escapes a
    # path segment, and percent-encoded when used.
    "item_id": re.compile(_UUID),
    "collection": re.compile(r"[^\x00-\x1f\x7f/\\?#%]{1,200}"),
}

_NONE = frozenset()
_KEY = frozenset({PUBLISHABLE})
_BOTH = frozenset({PUBLISHABLE, SESSION})
_TOKEN = frozenset({SESSION})
_DEVICE = frozenset({SESSION, INSTALL})
# The download asks for gzip itself, so Qt hands over the compressed body and the
# plugin unzips it: whole and flat in memory on Qt 5 and Qt 6 (spike S4).
_GZIP = (("Accept-Encoding", "gzip"),)

# The calls of phases 1 and 2, exactly those of docs/plan.md section 6 and figs 2
# and 6; each carries the first phase allowed to make it, and none is allowed in phase 0.
ROUTES = {
    route.name: route
    for route in (
        Route("app_config", "GET", "portal", "/api/app-config", _NONE, 1),
        Route("otp", "POST", "gotrue", "/auth/v1/otp", _KEY, 1),
        Route("verify", "POST", "gotrue", "/auth/v1/verify", _KEY, 1),
        Route("refresh", "POST", "gotrue", "/auth/v1/token", _KEY, 1, "grant_type=refresh_token"),
        Route("logout", "POST", "gotrue", "/auth/v1/logout", _BOTH, 1, "scope=local"),
        Route("device_register", "POST", "portal", "/api/devices", _TOKEN, 1),
        Route("device_remove", "DELETE", "portal", "/api/devices", _TOKEN, 1),
        Route("memberships", "GET", "portal", "/api/orgs/memberships", _TOKEN, 1),
        Route("invitations", "GET", "portal", "/api/orgs/invitations", _TOKEN, 1),
        Route("content", "GET", "portal", "/api/content", _TOKEN, 1, query_params=("limit", "cursor")),
        Route("project", "GET", "sync", "/v1/projects/{project_id}", _DEVICE, 1),
        Route("download", "GET", "sync", "/v1/projects/{project_id}/download", _DEVICE, 1, fixed_headers=_GZIP),
        # Phase 2, Get the latest: reads only (docs/phase-2.md section 4.1). There is no push.
        Route(
            "pull", "GET", "sync", "/v1/projects/{project_id}/pull", _DEVICE, 2,
            query_params=("since", "limit", "install_id", "cursor_version", "cursor_uuid", "cursor_table"),
        ),
        Route("schema_delta", "GET", "sync", "/v1/projects/{project_id}/schema-delta", _DEVICE, 2, query_params=("from", "to")),
        # Phase 2b, Cloud Content: a web map's definition and a WFS's collections. Reads
        # only, with the session; the WFS takes no device place, so no install id
        # (docs/phase-2b.md section 4.1). A web map's layers are WFS layers (D64).
        Route("web_map", "GET", "portal", "/api/web-maps/{item_id}", _TOKEN, PHASE_2B),
        Route("wfs_collections", "GET", "sync", "/v1/wfs/{item_id}/collections", _TOKEN, PHASE_2B),
    )
}

_PLACEHOLDER = re.compile(r"\{([a-z_]+)\}")


def allowed_routes(phase):
    return sorted(name for name, route in ROUTES.items() if route.since <= phase)


@dataclass(frozen=True)
class Prepared:
    route: str
    method: str
    url: str
    headers: tuple  # ((name, value), ...)
    body: bytes | None


def _check_parameter(name, value, route_name=""):
    pattern = PARAMETER_PATTERNS.get(f"{route_name}.{name}") or PARAMETER_PATTERNS.get(name)
    # fullmatch, not match: "$" would let a trailing newline through.
    if pattern is None or not isinstance(value, str) or not pattern.fullmatch(value):
        raise Refused(f"parameter {name} is missing or not in its expected form")
    return quote(value, safe="")


def _fill_query(route, query):
    unknown = set(query) - set(route.query_params)
    if unknown:
        raise Refused(f"unexpected query parameters {sorted(unknown)}")
    parts = [route.query] if route.query else []
    for name in route.query_params:  # a fixed order, whatever order they came in
        if name in query and query[name] is not None:
            parts.append(f"{name}={_check_parameter(name, query[name], route.name)}")
    return "&".join(parts)


def _fill_path(template, params):
    names = _PLACEHOLDER.findall(template)
    extra = set(params) - set(names)
    if extra:
        raise Refused(f"unexpected parameters {sorted(extra)}")

    def one(match):
        name = match.group(1)
        return _check_parameter(name, params.get(name))

    return _PLACEHOLDER.sub(one, template)


def _origin_for(route, host_set, gotrue_origin, sync_origin):
    if route.host == "portal":
        return host_set.portal
    if route.host == "gotrue":
        if host_set.local:
            return host_set.gotrue
        accepted = accept_gotrue_origin(gotrue_origin)
        if accepted is None:
            raise Refused("no usable GoTrue address from app-config yet")
        return accepted
    if route.host == "sync":
        return host_set.sync if host_set.local else accept_sync_origin(sync_origin)
    raise Refused(f"unknown host key {route.host!r}")


def _check_scheme(url, host_set):
    parts = urlsplit(url)
    if parts.scheme == "https":
        return
    if host_set.local and parts.scheme == "http" and parts.hostname in ("127.0.0.1", "localhost"):
        return
    raise Refused("plain HTTP is allowed only to the local stack")


def prepare(
    route_name,
    *,
    host_set=PRODUCTION,
    params=None,
    query=None,
    gotrue_origin=None,
    sync_origin=None,
    apikey=None,
    bearer=None,
    install_id=None,
    body=None,
    environ=None,
):
    """Check a request against every rule and return it ready to send."""
    route = ROUTES.get(route_name)
    if route is None:
        raise Refused(f"no route called {route_name!r}")
    phase = effective_phase(host_set, environ)
    if route.since > phase:
        raise Refused(f"{route_name} is not allowed in phase {phase}")
    origin = _origin_for(route, host_set, gotrue_origin, sync_origin)
    url = origin + _fill_path(route.path, params or {})
    query_string = _fill_query(route, query or {})
    if query_string:
        url += "?" + query_string
    _check_scheme(url, host_set)
    headers = []
    if PUBLISHABLE in route.carries:
        if not apikey:
            raise Refused(f"{route_name} needs the publishable key")
        headers.append(("apikey", apikey))
    if SESSION in route.carries:
        if not bearer:
            raise Refused(f"{route_name} needs a session")
        headers.append(("Authorization", "Bearer " + bearer))
    if INSTALL in route.carries:
        if not install_id or not isinstance(install_id, str) or len(install_id) > 128:
            raise Refused(f"{route_name} needs this install's id")
        headers.append(("X-Mapit-Install-Id", install_id))
    headers.extend(route.fixed_headers)
    if body is not None or route.method == "POST":
        headers.append(("Content-Type", "application/json"))
    return Prepared(route_name, route.method, url, tuple(headers), body)


# --- The addresses QGIS's own providers are given (phase 2b, D50) ------------------
#
# A WFS layer, and each layer of a web map, is read by QGIS's WFS provider, not by
# this module. wfs_address is the only address the plugin hands it, and is_layer_address is the rule the request guard (layers.py)
# holds every request of a Mapit layer to, redirects and next pages included.

LAYER_MARKER = "X-Mapit-Layer"  # carried by the plugin's auth config; the guard removes it
REFUSED_ADDRESS = "mapit-refused:"  # a scheme Qt does not know: it fails before sending
_LAYER_PATH = re.compile(r"/v1/wfs/" + _UUID + r"(/[^?#]*)?")


def layer_origin(host_set=PRODUCTION, sync_origin=None):
    """The origin Mapit layers read from: the sync service's."""
    return host_set.sync if host_set.local else accept_sync_origin(sync_origin)


def wfs_address(item_id, host_set=PRODUCTION, sync_origin=None):
    """A WFS's WFS 2.0 endpoint, for QGIS's WFS provider (D63).

    Not its OGC API Features landing page: QGIS's OAPIF provider refuses a landing
    page with no OpenAPI "service-desc" link (qgsoapiflandingpagerequest.cpp:142 on
    3.44 and 4.2), and the service publishes none. WFS 2.0 is the endpoint QGIS has
    read from the service since September, behind the same authorizeWFS.
    """
    url = layer_origin(host_set, sync_origin) + "/v1/wfs/" + _check_parameter("item_id", item_id) + "/wfs"
    _check_scheme(url, host_set)
    return url


def wfs_type_name(collection):
    """The feature type a collection is published as: "mapit:" and the service's XML-safe name
    (geopackage-service internal/api/wfs2.go typeName)."""
    out = []
    for i, c in enumerate(collection):
        ok = c.isalpha() or c == "_" or (i > 0 and (c.isdecimal() or c in "-."))
        out.append(c if ok else "_")
    return "mapit:" + "".join(out)


def is_layer_address(url, host_set=PRODUCTION, sync_origin=None):
    """Whether a request of a Mapit layer may go to url, with the session (D50).

    Only the sync service's /v1/wfs/<item id>/... path, over HTTPS (HTTP to loopback
    on the local stack), on its own origin exactly: no user part, no other port.
    """
    if not isinstance(url, str) or any(ord(c) < 0x21 or ord(c) > 0x7E or c == "\\" for c in url):
        return False
    try:
        parts = urlsplit(url)
        origin = urlsplit(layer_origin(host_set, sync_origin))
        port, expected = parts.port, origin.port
    except ValueError:
        return False
    if "@" in parts.netloc or parts.scheme != origin.scheme or parts.fragment:
        return False
    if (parts.hostname or "") != (origin.hostname or "") or port != expected:
        return False
    if "%2f" in parts.path.lower() or "%5c" in parts.path.lower() or "/../" in parts.path + "/":
        return False
    try:
        _check_scheme(url, host_set)
    except Refused:
        return False
    return bool(_LAYER_PATH.fullmatch(parts.path))


def install_request_guard(allowed):
    """Register the request guard (D50); its id, for remove_request_guard.

    allowed(url) is the rule, called on whatever thread QGIS sends from. The guard
    acts only on a request carrying LAYER_MARKER, which only the plugin's auth config
    adds: the marker goes, the disk cache is neither read nor written, and a request
    not allowed loses its bearer and its address, so Qt fails it before sending.
    """
    from qgis.core import QgsNetworkAccessManager
    from qgis.PyQt.QtCore import QByteArray, QUrl
    from qgis.PyQt.QtNetwork import QNetworkRequest

    marker = LAYER_MARKER.encode("ascii")
    attribute = QNetworkRequest.Attribute

    def guard(request):
        if not request.hasRawHeader(marker):
            return  # not a Mapit layer's request
        request.setRawHeader(marker, QByteArray())  # a null value removes the header (spike S9)
        request.setAttribute(attribute.CacheSaveControlAttribute, False)
        request.setAttribute(attribute.CacheLoadControlAttribute, QNetworkRequest.CacheLoadControl.AlwaysNetwork)
        if not allowed(request.url().toString(QUrl.ComponentFormattingOption.FullyEncoded)):
            request.setRawHeader(b"Authorization", QByteArray())
            request.setUrl(QUrl(REFUSED_ADDRESS))

    return QgsNetworkAccessManager.setRequestPreprocessor(guard)


def remove_request_guard(guard_id):
    from qgis.core import QgsNetworkAccessManager

    QgsNetworkAccessManager.removeRequestPreprocessor(guard_id)


# --- The transport (D21, D24) ---------------------------------------------------
#
# QGIS is imported inside these functions so that everything above stays plain
# Python, checked on every push without QGIS.


@dataclass(frozen=True)
class Result:
    status: int
    body: bytes
    headers: dict  # lower-case names


def _request(prepared):
    from qgis.PyQt.QtCore import QUrl
    from qgis.PyQt.QtNetwork import QNetworkRequest

    request = QNetworkRequest(QUrl(prepared.url))
    attribute = QNetworkRequest.Attribute
    request.setAttribute(attribute.RedirectPolicyAttribute, QNetworkRequest.RedirectPolicy.ManualRedirectPolicy)
    request.setAttribute(attribute.CacheLoadControlAttribute, QNetworkRequest.CacheLoadControl.AlwaysNetwork)
    request.setAttribute(attribute.CacheSaveControlAttribute, False)
    for name, value in prepared.headers:
        request.setRawHeader(name.encode("ascii"), value.encode("utf-8"))
    return request


def _send(manager, prepared):
    from qgis.PyQt.QtCore import QByteArray

    request = _request(prepared)
    body = QByteArray(prepared.body or b"")
    if prepared.method == "GET":
        return manager.get(request)
    if prepared.method == "POST":
        return manager.post(request, body)
    if prepared.method == "DELETE":
        return manager.sendCustomRequest(request, b"DELETE", body)
    raise Refused(f"method {prepared.method} is not supported")


class _Watch:
    """What happened to one reply that its status alone does not say."""

    def __init__(self, reply, feedback):
        self.certificate = False
        self.cancelled = False
        self._reply = reply
        # Connected after QGIS's own handler, which may already have accepted
        # the certificate from its dialog or a saved exception. Aborting here,
        # during the handshake, stops the request before its headers leave.
        reply.sslErrors.connect(self._on_certificate_errors)
        if feedback is not None:
            feedback.canceled.connect(self._on_cancel)
            # A signal-to-slot connection, so the abort runs in the reply's
            # own thread whichever thread cancels.
            feedback.canceled.connect(reply.abort)
            if feedback.isCanceled():
                self._on_cancel()
                reply.abort()

    def _on_certificate_errors(self, _errors):
        self.certificate = True
        self._reply.abort()

    def _on_cancel(self):
        self.cancelled = True


def _outcome(reply, watch):
    from qgis.PyQt.QtNetwork import QNetworkReply, QNetworkRequest

    if watch.certificate:
        raise NetError(CERTIFICATE, "the connection's certificate is not valid")
    if watch.cancelled:
        raise NetError(CANCELLED)
    status = reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute)
    if status is None:
        error = reply.error()
        errors = QNetworkReply.NetworkError
        if error == errors.OperationCanceledError:
            # Not cancelled by us, so QGIS's inactivity timeout aborted it.
            raise NetError(TIMEOUT, reply.errorString())
        if error == errors.SslHandshakeFailedError:
            raise NetError(CERTIFICATE, reply.errorString())
        raise NetError(OFFLINE, reply.errorString())
    status = int(status)
    if 300 <= status < 400:
        raise NetError(REDIRECT, f"the server answered {status}; redirects are never followed")
    # Qt sets an error on 4xx and 5xx answers too; those are Results the caller
    # reads. On a 2xx, an error means the body is not whole.
    if 200 <= status < 300 and reply.error() != QNetworkReply.NetworkError.NoError:
        if reply.error() == QNetworkReply.NetworkError.OperationCanceledError:
            raise NetError(TIMEOUT, reply.errorString())
        raise NetError(INCOMPLETE, reply.errorString())
    return Result(status, bytes(reply.readAll()), _headers(reply))


def _headers(reply):
    return {
        bytes(name).decode("latin-1").lower(): bytes(value).decode("latin-1")
        for name, value in reply.rawHeaderPairs()
    }


def _on_main_thread():
    from qgis.PyQt.QtCore import QCoreApplication, QThread

    app = QCoreApplication.instance()
    return app is not None and QThread.currentThread() == app.thread()


def send(prepared, feedback=None):
    """Send and wait. Only from a QgsTask's run(): never the main thread."""
    from qgis.core import QgsNetworkAccessManager
    from qgis.PyQt.QtCore import QEventLoop

    if _on_main_thread():
        raise RuntimeError("net.send blocks; call it from a QgsTask, never the main thread")
    manager = QgsNetworkAccessManager.instance()  # this thread's own manager
    loop = QEventLoop()
    reply = _send(manager, prepared)
    watch = _Watch(reply, feedback)
    reply.finished.connect(loop.quit)
    if not reply.isFinished():
        loop.exec()
    try:
        return _outcome(reply, watch)
    finally:
        reply.deleteLater()


_in_flight = set()


def start(prepared, on_finished, on_chunk=None, feedback=None, on_head=None):
    """Send asynchronously on the main thread; for downloads, which stream.

    For a 2xx answer, on_head(status, headers) is called once, before the first
    byte of the body is handed on, so a caller can refuse by cancelling the
    feedback; on_chunk(bytes) then receives the body as it arrives. on_finished
    (outcome) receives a Result (its body holds what on_chunk did not take) or a
    NetError. Returns the reply, for progress signals.
    """
    from qgis.core import QgsNetworkAccessManager
    from qgis.PyQt.QtNetwork import QNetworkRequest

    reply = _send(QgsNetworkAccessManager.instance(), prepared)
    watch = _Watch(reply, feedback)
    entry = (reply, watch)
    _in_flight.add(entry)

    headed = []

    def ready_read():
        status = reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute)
        if status is None or not 200 <= int(status) < 300 or watch.cancelled:
            return
        if not headed:
            headed.append(True)
            if on_head is not None:
                on_head(int(status), _headers(reply))
                if watch.cancelled:
                    return
        if on_chunk is not None:
            on_chunk(bytes(reply.readAll()))

    def finished():
        _in_flight.discard(entry)
        try:
            outcome = _outcome(reply, watch)
        except NetError as error:
            outcome = error
        reply.deleteLater()
        on_finished(outcome)

    reply.readyRead.connect(ready_read)
    reply.finished.connect(finished)
    return reply
