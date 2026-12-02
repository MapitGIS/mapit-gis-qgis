"""Mapit layers on the map: a WFS and a web map, read with the person's own session (phase 2b).

docs/phase-2b.md sections 4.2 to 4.7. QGIS's own providers read these layers, not
net.py, so three things hold them to the plugin's rules:

    the auth config        one APIHeader config per host set, with a fixed id, holding
    (D53, D57)             the access token and the marker header X-Mapit-Layer. Written
                           only when a Mapit layer is added, renewed while one is open,
                           removed when the session is forgotten or QGIS closes.

    the request guard      a request preprocessor: any request carrying the marker loses
    (D50)                  it, is never saved to or read from the disk cache, and keeps
                           the bearer only on the sync service's /v1/wfs/<item>/ path;
                           anywhere else its address becomes "mapit-refused:", which Qt
                           fails before anything is sent (spike S9).

    taking off (D56)       when the session is forgotten, every Mapit layer leaves the
                           project, which also releases QGIS's feature cache.

A Mapit layer is one whose source names the plugin's auth config id. A WFS is added
through QGIS's WFS 2.0 provider (D63); a web map as a group of WFS layers, one for each
of its layers, styled from the rules webmap.py makes (D64).
"""

import re
import threading

from . import net
from . import webmap
from .cloud import session as _session

AUTH_NAME = "Mapit GIS Cloud layers"
# The name a plugin before 0.3.1 gave the same config: still ours, renamed at the next write.
LEGACY_AUTH_NAMES = ("Mapit Cloud layers",)
AUTH_METHOD = "APIHeader"
GROUP_PROPERTY = "mapit_gis/group"
RENEW_MARGIN_SECONDS = 300
TICK_MS = 60_000
WFS_PAGE_SIZE = "1000"  # D58

# What adding reports.
ADDED = "added"
GONE = "gone"  # 404: not shared with the person any more, or deleted
NOT_READY = "not_ready"  # 503: the WFS is still being built
NOTHING = "nothing"  # nothing in it QGIS could draw
NOT_KEPT = "not_kept"  # the auth config could not be stored (master password refused)
FOREIGN = "foreign"  # a config with our id that is not ours (D57)
EXPIRED = _session.EXPIRED
UNREACHABLE = "unreachable"
FAILED = "failed"


def config_id(host_set_name):
    """Seven characters, as QGIS's auth config ids are: one per host set."""
    fixed = {"production": "mapitpr", "local": "mapitlo"}
    if host_set_name in fixed:
        return fixed[host_set_name]
    return "mapit" + (re.sub(r"[^a-z0-9]", "", host_set_name.lower()) + "xx")[:2]


# --- the request guard (D50) -------------------------------------------------------------------


class Guard:
    """The request preprocessor. Its rule is net.is_layer_address; it runs on any thread."""

    def __init__(self, host_set):
        self._host_set = host_set
        self._sync_origin = None
        self._lock = threading.Lock()
        self._id = None

    def set_sync_origin(self, origin):
        with self._lock:
            self._sync_origin = origin

    def allowed(self, url):
        with self._lock:
            origin = self._sync_origin
        return net.is_layer_address(url, self._host_set, origin)

    def install(self):
        if self._id is None:
            self._id = net.install_request_guard(self.allowed)
        return self._id

    def remove(self):
        if self._id is not None:
            net.remove_request_guard(self._id)
            self._id = None


# --- the auth config (D53, D57) ------------------------------------------------------------------


class AuthConfig:
    """The plugin's one APIHeader config for a host set."""

    def __init__(self, host_set_name, manager=None):
        if manager is None:
            from qgis.core import QgsApplication

            manager = QgsApplication.authManager()
        self._m = manager
        self.id = config_id(host_set_name)
        self.written = False  # by this QGIS run

    def exists(self):
        return not self._m.isDisabled() and self.id in self._m.configIds()

    def is_ours(self):
        """True when there is no config with our id, or it is the one we write."""
        from qgis.core import QgsAuthMethodConfig

        if not self.exists():
            return True
        found = QgsAuthMethodConfig()
        loaded = self._m.loadAuthenticationConfig(self.id, found, False)
        if isinstance(loaded, tuple):
            loaded, found = loaded[0], loaded[1]
        return bool(loaded) and found.method() == AUTH_METHOD and found.name() in (AUTH_NAME, *LEGACY_AUTH_NAMES)

    def write(self, access):
        """Store the token; FOREIGN, NOT_KEPT, or None when it is stored."""
        from qgis.core import QgsAuthMethodConfig

        if self._m.isDisabled():
            return NOT_KEPT
        if not self.is_ours():
            return FOREIGN
        config = QgsAuthMethodConfig(AUTH_METHOD)
        config.setId(self.id)
        config.setName(AUTH_NAME)
        config.setConfig("Authorization", "Bearer " + access)
        config.setConfig(net.LAYER_MARKER, "1")
        if self.exists():
            stored = self._m.updateAuthenticationConfig(config)
        else:
            stored = self._m.storeAuthenticationConfig(config)
        if isinstance(stored, tuple):
            stored = stored[0]
        if not stored:
            return NOT_KEPT
        self.written = True
        return None

    def remove(self):
        if self.exists() and self.is_ours():
            self._m.removeAuthenticationConfig(self.id)


# --- the layers -------------------------------------------------------------------------------------


class Outcome:
    def __init__(self, kind, title="", skipped=()):
        self.kind = kind
        self.title = title
        self.skipped = tuple(skipped)


class LayerKeeper:
    """Adds Mapit layers, keeps them signed in, and takes them off (sections 4.3, 4.5, 4.6)."""

    def __init__(self, session, guard, auth=None, project=None, canvas=None, notify=None, timer=None):
        self.session = session
        self.guard = guard
        self.auth = auth or AuthConfig(session.host_set.name)
        self._project = project
        self._canvas = canvas
        self._notify = notify or (lambda _sentence: None)
        self._resourced = False
        self._timer = timer
        if self._timer is None:
            from qgis.PyQt.QtCore import QTimer

            self._timer = QTimer()
            self._timer.setInterval(TICK_MS)
        self._timer.timeout.connect(self.tick)
        session.on_access(self._access_changed)

    # --- QGIS's project and canvas ---------------------------------------------------------

    def project(self):
        if self._project is None:
            from qgis.core import QgsProject

            return QgsProject.instance()
        return self._project

    def canvas(self):
        if self._canvas is not None:
            return self._canvas
        try:
            from qgis.utils import iface
        except ImportError:
            return None
        return iface.mapCanvas() if iface is not None else None

    def mapit_layers(self):
        marker = f"authcfg={self.auth.id}"
        return [layer for layer in self.project().mapLayers().values() if marker in layer.source()]

    # --- the session's token (D53) ------------------------------------------------------------

    def _access_changed(self, access):
        if access is None:
            self.take_off()
            return
        self.guard.set_sync_origin(self.session.config.current.sync_origin)
        if self.auth.exists() and self.auth.is_ours():
            if self.auth.write(access) is None:
                self._timer.start()
                if not self._resourced:
                    self._resource()

    def tick(self):
        """Renew a few minutes before the token ends, while a Mapit layer is open."""
        if not self.mapit_layers():
            return
        if self.session.signed_in and self.session.access_expired(margin=RENEW_MARGIN_SECONDS):
            self.session.refresh(lambda _outcome: None)

    def _resource(self):
        """Once a run: bring back the Mapit layers of a project opened before signing in."""
        from qgis.core import QgsDataProvider

        self._resourced = True
        for layer in self.mapit_layers():
            layer.setDataSource(layer.source(), layer.name(), layer.providerType(), QgsDataProvider.ProviderOptions())
            layer.triggerRepaint()

    def take_off(self):
        """Every Mapit layer leaves the map, and the auth config goes (D56)."""
        self._timer.stop()
        layers = self.mapit_layers()
        project = self.project()
        if layers:
            project.removeMapLayers([layer.id() for layer in layers])
            self._remove_empty_groups(project.layerTreeRoot())
            self._notify(None)
        self.auth.remove()

    def _remove_empty_groups(self, root):
        for group in list(root.findGroups(True)):
            if group.customProperty(GROUP_PROPERTY) and not group.findLayers():
                parent = group.parent()
                if parent is not None:
                    parent.removeChildNode(group)

    def unload(self):
        self._timer.stop()
        if self.auth.written:
            self.auth.remove()

    # --- adding --------------------------------------------------------------------------------

    def _ensure(self, then, done, title):
        """Write the config with a current token, then then(); else done(Outcome)."""

        def have(outcome, access):
            if outcome.kind != _session.OK or not access:
                done(Outcome(EXPIRED if outcome.kind == EXPIRED else UNREACHABLE, title))
                return
            refused = self.auth.write(access)
            if refused:
                done(Outcome(refused, title))
                return
            self.guard.set_sync_origin(self.session.config.current.sync_origin)
            self._resourced = True  # nothing older to bring back once this run has written it
            self._timer.start()
            then()

        self.session.with_access(have, margin=RENEW_MARGIN_SECONDS)

    def _read(self, route, params, done):
        """session.call for a read; done(kind, body)."""

        def finished(outcome):
            if outcome.kind == EXPIRED:
                done(EXPIRED, None)
            elif outcome.kind != _session.OK:
                done(UNREACHABLE if outcome.message in (net.OFFLINE, net.TIMEOUT) else FAILED, None)
            elif outcome.result.status == 404:
                done(GONE, None)
            elif outcome.result.status == 422:
                done(NOTHING, None)
            elif outcome.result.status == 503:
                done(NOT_READY, None)
            elif not 200 <= outcome.result.status < 300:
                done(FAILED, None)
            else:
                done(ADDED, outcome.result.body)

        sync_origin = self.session.config.current.sync_origin
        self.session.call(
            lambda access: net.prepare(route, host_set=self.session.host_set, params=params,
                                       sync_origin=sync_origin, bearer=access),
            finished,
            "Mapit GIS Cloud: " + route.replace("_", " "),
        )

    def add_wfs(self, item, done):
        """A WFS's collections, one layer each, grouped when more than one (4.5)."""

        def read(kind, body):
            if kind != ADDED:
                done(Outcome(kind, item.title))
                return
            collections = webmap.parse_collections(body)
            if not collections:
                done(Outcome(NOTHING if collections == [] else FAILED, item.title))
                return
            self._ensure(lambda: done(self._add_wfs_layers(item, collections)), done, item.title)

        self._read("wfs_collections", {"item_id": item.id}, read)

    def _wfs_layer(self, item_id, collection, title):
        """One collection of a WFS as a read-only QGIS layer, or None if QGIS cannot read it."""
        from qgis.core import QgsDataSourceUri, QgsVectorLayer

        url = net.wfs_address(item_id, self.session.host_set, self.session.config.current.sync_origin)
        uri = QgsDataSourceUri()
        uri.setParam("url", url)
        uri.setParam("typename", net.wfs_type_name(collection))
        uri.setParam("version", "2.0.0")
        uri.setParam("pagingEnabled", "true")
        uri.setParam("pageSize", WFS_PAGE_SIZE)
        # The service's DescribeFeatureType names only the geometry kind; a feature with a height
        # (a phone's GNSS) carries a third ordinate in its GML. QGIS 4 then refuses the features
        # unless it reads one first to learn the layer's real type (the owner's try, 2026-10-09).
        # QGIS 3.44's provider has no such setting and ignores it.
        uri.setParam("forceInitialGetFeature", "true")
        uri.setAuthConfigId(self.auth.id)
        layer = QgsVectorLayer(uri.uri(False), title, "WFS")
        if not layer.isValid():
            return None
        layer.setReadOnly(True)
        return layer

    def _add_wfs_layers(self, item, collections):
        added, skipped = [], []
        for collection, title in collections:
            layer = self._wfs_layer(item.id, collection, title)
            if layer is None:
                skipped.append(title)
            else:
                added.append(layer)
        if not added:
            return Outcome(NOTHING, item.title, skipped)
        self._place(item.title, added, group=len(added) > 1)
        return Outcome(ADDED, item.title, skipped)

    def add_web_map(self, item, done):
        """A web map as a group of WFS layers, styled as the portal draws it (4.6, D64)."""

        def read(kind, body):
            if kind != ADDED:
                done(Outcome(kind, item.title))
                return
            found = webmap.parse_web_map(body)
            if found is None:
                done(Outcome(FAILED, item.title))
                return
            if not found.layers:
                done(Outcome(NOTHING, found.title))
                return
            self._ensure(lambda: done(self._add_web_map_layers(found)), done, found.title)

        self._read("web_map", {"item_id": item.id}, read)

    def _add_web_map_layers(self, found):
        added, skipped, visible = [], [], {}
        for entry in found.layers:
            title = (entry.style.get("title") if isinstance(entry.style.get("title"), str) else "") or entry.collection
            layer = self._wfs_layer(entry.wfs, entry.collection, title)
            if layer is None or _geometry_kind(layer) is None:
                skipped.append(title)  # not shared with the person, gone, or nothing to draw
                continue
            style = webmap.layer_style(entry, _field_kinds(layer))
            layer.setName(style.title)
            apply_style(layer, style)
            added.append(layer)
            visible[layer.id()] = entry.visible
        if not added:
            return Outcome(NOTHING, found.title, skipped)
        # The portal draws the first layer at the bottom; QGIS draws the top of the tree last.
        self._place(found.title, list(reversed(added)), group=True, visible=visible)
        self._go_to(found, added)
        return Outcome(ADDED, found.title, skipped)

    def _place(self, title, layers, group, visible=None):
        project = self.project()
        root = project.layerTreeRoot()
        parent = root
        if group:
            parent = root.insertGroup(0, title)
            parent.setCustomProperty(GROUP_PROPERTY, True)
        for position, layer in enumerate(layers):
            project.addMapLayer(layer, False)
            node = parent.insertLayer(position if group else 0, layer)
            if visible is not None:
                node.setItemVisibilityChecked(visible.get(layer.id(), True))

    def _go_to(self, found, layers):
        canvas = self.canvas()
        if canvas is None:
            return
        from qgis.core import QgsCoordinateReferenceSystem, QgsCoordinateTransform, QgsPointXY, QgsRectangle

        wgs84 = QgsCoordinateReferenceSystem("EPSG:4326")
        to_map = QgsCoordinateTransform(wgs84, canvas.mapSettings().destinationCrs(), self.project())
        try:
            if found.view is not None:
                lon, lat, zoom = found.view
                canvas.setCenter(to_map.transform(QgsPointXY(lon, lat)))
                canvas.zoomScale(webmap.view_scale(zoom))
                return
            box = QgsRectangle()
            box.setNull()
            for layer in layers:
                extent = layer.extent()
                if not extent.isNull() and not extent.isEmpty():
                    to_wgs84 = QgsCoordinateTransform(layer.crs(), wgs84, self.project())
                    box.combineExtentWith(to_wgs84.transformBoundingBox(extent))
            if not box.isNull():
                canvas.setExtent(to_map.transformBoundingBox(box))
                canvas.refresh()
        except Exception:  # noqa: BLE001 (a view QGIS cannot reach leaves the map where it was)
            return


# --- styling a web map's layer (D60, D64) ---------------------------------------------------------


def _geometry_kind(layer):
    from qgis.core import Qgis

    return {Qgis.GeometryType.Point: webmap.POINT, Qgis.GeometryType.Line: webmap.LINE,
            Qgis.GeometryType.Polygon: webmap.POLYGON}.get(layer.geometryType())


def _field_kinds(layer):
    return {f.name(): "number" if f.isNumeric() else "string" for f in layer.fields()}


def _rgba(colour, alpha=1.0):
    value = colour.lstrip("#")
    if len(value) == 3:
        value = "".join(c * 2 for c in value)
    r, g, b = (int(value[i:i + 2], 16) for i in (0, 2, 4))
    return f"{r},{g},{b},{int(round(max(0.0, min(1.0, alpha)) * 255))}"


def _symbol(geometry, colour, look):
    from qgis.core import QgsFillSymbol, QgsLineSymbol, QgsMarkerSymbol

    if geometry == webmap.POINT:
        return QgsMarkerSymbol.createSimple({
            "name": "circle", "color": _rgba(colour), "outline_color": _rgba(look.point_outline),
            "outline_width": str(look.point_outline_width), "outline_width_unit": "Pixel",
            "size": str(look.point_size), "size_unit": "Pixel",
        })
    if geometry == webmap.LINE:
        return QgsLineSymbol.createSimple({
            "line_color": _rgba(colour), "line_width": str(look.line_width), "line_width_unit": "Pixel",
            "capstyle": "round", "joinstyle": "round",
        })
    return QgsFillSymbol.createSimple({
        "color": _rgba(colour, look.fill_opacity), "style": "solid",
        "outline_color": _rgba(look.polygon_outline or colour), "outline_style": "solid",
        "outline_width": str(look.polygon_outline_width), "outline_width_unit": "Pixel",
    })


def apply_style(layer, style):
    """A web map layer's classes, labels, zoom range and opacity, on a QGIS vector layer."""
    from qgis.core import QgsRuleBasedRenderer, QgsSingleSymbolRenderer

    geometry = _geometry_kind(layer)
    look = style.look
    rules = style.rules
    if len(rules) == 1 and rules[0].expression is None:
        layer.setRenderer(QgsSingleSymbolRenderer(_symbol(geometry, rules[0].colour, look)))
    else:
        root = QgsRuleBasedRenderer.Rule(None)
        for rule in rules:
            root.appendChild(QgsRuleBasedRenderer.Rule(
                _symbol(geometry, rule.colour, look), 0, 0, rule.expression or "", rule.name or style.title))
        layer.setRenderer(QgsRuleBasedRenderer(root))
    layer.setOpacity(look.opacity)
    if style.min_scale or style.max_scale:
        layer.setScaleBasedVisibility(True)
        layer.setMinimumScale(style.min_scale)
        layer.setMaximumScale(style.max_scale)
    if style.labelled:
        _apply_labels(layer, style, geometry)


def _apply_labels(layer, style, geometry):
    from qgis.core import (
        Qgis,
        QgsPalLayerSettings,
        QgsRuleBasedLabeling,
        QgsTextBufferSettings,
        QgsTextFormat,
        QgsVectorLayerSimpleLabeling,
    )
    from qgis.PyQt.QtGui import QColor

    look = style.look
    settings = QgsPalLayerSettings()
    settings.fieldName = look.label_field
    settings.isExpression = False
    text = QgsTextFormat()
    text.setSize(look.label_size)
    text.setSizeUnit(Qgis.RenderUnit.Pixels)
    text.setColor(QColor(look.label_colour))
    buffer = QgsTextBufferSettings()
    buffer.setEnabled(look.halo)
    buffer.setSize(1.2)
    buffer.setSizeUnit(Qgis.RenderUnit.Pixels)
    buffer.setColor(QColor(look.halo_colour))
    text.setBuffer(buffer)
    settings.setFormat(text)
    if geometry == webmap.LINE:
        settings.placement = Qgis.LabelPlacement.Line
    else:
        settings.placement = Qgis.LabelPlacement.OverPoint
        if geometry == webmap.POINT:
            settings.quadOffset = Qgis.LabelQuadrantPosition.Below
    if style.label_expression:
        root = QgsRuleBasedLabeling.Rule(None)
        root.appendChild(QgsRuleBasedLabeling.Rule(settings, 0, 0, style.label_expression, style.title))
        layer.setLabeling(QgsRuleBasedLabeling(root))
    else:
        layer.setLabeling(QgsVectorLayerSimpleLabeling(settings))
    layer.setLabelsEnabled(True)
