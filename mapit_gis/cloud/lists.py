"""The organisation, its invitations and its Cloud Content (plan 7.3, 7.4; phase-1.md 3.4; phase-2b.md 4.4).

The portal answers, as the caller:

    GET /api/orgs/memberships   { memberships: [{org_id, org_name, role, role_v2, status, approved_at}] }
    GET /api/orgs/invitations   { invitations: [{token, org_id, org_name, role, role_v2, invited_by, expires_at}] }
    GET /api/content            { items: [{id, type, title, sharing, updated_at, org: {id, name} | null, mine}],
                                  next_cursor }

(cloud-platform src/app/api/orgs/memberships/route.ts:6-52, orgs/invitations/route.ts:6-86,
content/route.ts:9-107). Its errors are { error: <code>, message }; nothing here reads the sync
service's shape. An invitation's `token` is dropped as the answer is read: the plugin never
keeps it or shows it (phase-1.md 3.4).

The content list is kept by type: cloud projects (`geopackage`), web maps (`web_map`) and WFS
(`wfs`), the working organisation's only. It is read for every active membership, viewers
included, since a viewer reads the web maps and WFS shared with them (phase 2b, D54); only
projects need a membership that may download.

A read that fails keeps what was last heard and says so; it never shows as "no organisation".
The last lists are kept per account under mapit_gis/<host set>/<user id>/lists/ and deleted at
sign-out (D37); the working organisation choice beside them is kept.
"""

import json
from dataclasses import asdict, dataclass

from .. import net
from . import session as _session

MAX_PAGES = 20  # as Android (CloudProjects.kt:514)
PAGE_SIZE = "50"

ACTIVE = "active"
PENDING = "pending"
PAUSED = "paused"
VIEWER = "viewer"

# What a refresh reports.
HEARD = "heard"
LAST_HEARD = "last_heard"  # the read failed; what was last heard is shown
EXPIRED = _session.EXPIRED


@dataclass(frozen=True)
class Membership:
    org_id: str
    org_name: str
    role: str  # role_v2 when given, as Android reads it (MapitCloud.kt:1063-1065)
    status: str

    @property
    def can_download(self):
        """The sync service refuses a viewer and a member not active (auth.go:450-463)."""
        return self.status == ACTIVE and self.role != VIEWER


@dataclass(frozen=True)
class Invitation:
    org_id: str
    org_name: str
    role: str
    invited_by: str | None


@dataclass(frozen=True)
class Item:
    """A content item the dock lists: a cloud project, a web map or a WFS."""

    id: str
    title: str
    updated_at: str


Project = Item  # the name the copies and downloads use

# The content types the dock lists, by the portal's names (cloud-platform src/lib/content.ts:11).
PROJECTS = "geopackage"
WEB_MAPS = "web_map"
WFS = "wfs"
KINDS = (PROJECTS, WEB_MAPS, WFS)


def _load(body):
    try:
        data = json.loads(body)
    except (TypeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _text(value):
    return value if isinstance(value, str) and value.strip() else None


def parse_memberships(body):
    data = _load(body)
    rows = data.get("memberships") if data else None
    if not isinstance(rows, list):
        return None
    found = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        org, name, status = _text(row.get("org_id")), _text(row.get("org_name")), _text(row.get("status"))
        role = _text(row.get("role_v2")) or _text(row.get("role"))
        if org and name and status and role:
            found.append(Membership(org, name, role, status))
    return found


def parse_invitations(body):
    data = _load(body)
    rows = data.get("invitations") if data else None
    if not isinstance(rows, list):
        return None
    found = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        org, name = _text(row.get("org_id")), _text(row.get("org_name"))
        role = _text(row.get("role_v2")) or _text(row.get("role")) or "contributor"
        if org and name:
            found.append(Invitation(org, name, role, _text(row.get("invited_by"))))  # never the token
    return found


def parse_content(body, org_id):
    """({kind: [Item]} for this organisation's items on the page, next cursor), or None."""
    data = _load(body)
    items = data.get("items") if data else None
    if not isinstance(items, list):
        return None
    found = {kind: [] for kind in KINDS}
    for item in items:
        if not isinstance(item, dict) or item.get("type") not in KINDS:
            continue
        org = item.get("org")
        if not isinstance(org, dict) or org.get("id") != org_id:
            continue
        item_id, title = _text(item.get("id")), _text(item.get("title"))
        if item_id and title and net.PARAMETER_PATTERNS["item_id"].fullmatch(item_id):
            found[item["type"]].append(Item(item_id, title, _text(item.get("updated_at")) or ""))
    cursor = data.get("next_cursor")
    return found, (cursor if isinstance(cursor, str) and cursor else None)


def parse_content_page(body, org_id):
    """(this organisation's GeoPackage projects on the page, next cursor), or None."""
    parsed = parse_content(body, org_id)
    return None if parsed is None else (parsed[0][PROJECTS], parsed[1])


def working(memberships, choice):
    """The organisation uploads and downloads follow (MapitCloud.kt:1526-1547).

    The stored choice while it is an active membership, else the first active one;
    with none active, the first membership, so its status sentence can be shown.
    """
    if not memberships:
        return None
    active = [m for m in memberships if m.status == ACTIVE]
    for membership in active:
        if membership.org_id == choice:
            return membership
    return active[0] if active else memberships[0]


class Lists:
    """What the dock shows about the account, kept on the main thread."""

    def __init__(self, session):
        self.session = session
        self.memberships = None  # None: nothing heard yet
        self.invitations = None
        self.projects = None
        self.web_maps = None
        self.wfs = None
        self.projects_org = None  # the organisation the content lists are for
        self.last_heard = set()  # which lists are showing what was last heard
        self.load()

    # --- kept between runs, per account (D37) ------------------------------------------

    def _store(self):
        mine = self.session.user_settings()
        return mine.scoped("lists") if mine else None

    def _drop_content(self):
        self.projects = self.web_maps = self.wfs = self.projects_org = None

    def load(self):
        self.memberships = self.invitations = None
        self._drop_content()
        self.last_heard = set()
        store = self._store()
        if store is None:
            return
        try:
            memberships = store.value("memberships")
            invitations = store.value("invitations")
            projects = store.value("projects")
            if memberships:
                self.memberships = [Membership(**row) for row in json.loads(memberships)]
            if invitations:
                self.invitations = [Invitation(**row) for row in json.loads(invitations)]
            if projects:
                kept = json.loads(projects)
                self.projects_org = kept["org_id"]
                self.projects = [Item(**row) for row in kept["items"]]
                # Kept since phase 2b; a list saved before it holds projects alone.
                self.web_maps = [Item(**row) for row in kept.get("web_maps", [])]
                self.wfs = [Item(**row) for row in kept.get("wfs", [])]
        except (TypeError, ValueError, KeyError):
            self.memberships = self.invitations = None
            self._drop_content()
        if self.memberships is not None:
            self.last_heard = {"account"}
            if self.projects is not None:
                self.last_heard.add("projects")

    def _save(self, name, value):
        store = self._store()
        if store is not None:
            store.set_value(name, json.dumps(value))

    # --- the working organisation -------------------------------------------------------------

    def working(self):
        mine = self.session.user_settings()
        choice = mine.value("working_org") if mine else None
        return working(self.memberships, choice)

    def active_memberships(self):
        return [m for m in (self.memberships or []) if m.status == ACTIVE]

    def choose(self, org_id):
        mine = self.session.user_settings()
        if mine is not None and any(m.org_id == org_id for m in self.active_memberships()):
            mine.set_value("working_org", org_id)
            if self.projects_org != org_id:
                self._drop_content()
                self.last_heard.discard("projects")

    # --- reading --------------------------------------------------------------------------------

    def _get(self, route, parse, done, query=None, description="Mapit GIS Cloud"):
        def finished(outcome):
            if outcome.kind == _session.OK and 200 <= outcome.result.status < 300:
                parsed = parse(outcome.result.body)
                if parsed is not None:
                    done(HEARD, parsed)
                    return
            done(EXPIRED if outcome.kind == _session.EXPIRED else LAST_HEARD, None)

        self.session.call(
            lambda access: net.prepare(route, host_set=self.session.host_set, bearer=access, query=query),
            finished,
            description,
        )

    def refresh_account(self, done):
        """Memberships, then invitations; done(HEARD, LAST_HEARD or EXPIRED)."""

        def memberships(kind, found):
            if kind == EXPIRED:
                done(EXPIRED)
                return
            if kind == HEARD:
                self.memberships = found
                self._save("memberships", [asdict(m) for m in found])
                self.last_heard.discard("account")
            else:
                self.last_heard.add("account")
            self._get("invitations", parse_invitations, lambda k, f: invitations(kind, k, f),
                      description="Mapit GIS Cloud: invitations")

        def invitations(first, kind, found):
            if kind == EXPIRED:
                done(EXPIRED)
                return
            if kind == HEARD:
                self.invitations = found
                self._save("invitations", [asdict(i) for i in found])
            else:
                self.last_heard.add("account")
            done(HEARD if first == HEARD and kind == HEARD else LAST_HEARD)

        self._get("memberships", parse_memberships, memberships, description="Mapit GIS Cloud: organisations")

    def refresh_projects(self, done):
        """The working organisation's content, for any active membership (D33, D54)."""
        membership = self.working()
        if membership is None or membership.status != ACTIVE:
            done(HEARD)  # nothing to ask for: the dock says why
            return
        org_id = membership.org_id
        pages = {kind: [] for kind in KINDS}

        def page(kind, found, number):
            if kind != HEARD:
                if kind == LAST_HEARD:
                    self.last_heard.add("projects")
                done(kind)
                return
            items, cursor = found
            for kind in KINDS:
                pages[kind].extend(items[kind])
            if cursor and number < MAX_PAGES:
                fetch(cursor, number + 1)
                return
            if self.working() is None or self.working().org_id != org_id:
                done(HEARD)  # the choice changed meanwhile; this answer is for another one
                return
            self.projects, self.web_maps, self.wfs = pages[PROJECTS], pages[WEB_MAPS], pages[WFS]
            self.projects_org = org_id
            self._save("projects", {
                "org_id": org_id,
                "items": [asdict(p) for p in self.projects],
                "web_maps": [asdict(m) for m in self.web_maps],
                "wfs": [asdict(w) for w in self.wfs],
            })
            self.last_heard.discard("projects")
            done(HEARD)

        def fetch(cursor, number):
            query = {"limit": PAGE_SIZE, "cursor": cursor}
            self._get("content", lambda body: parse_content(body, org_id),
                      lambda k, f: page(k, f, number), query=query, description="Mapit GIS Cloud: cloud content")

        fetch(None, 1)
