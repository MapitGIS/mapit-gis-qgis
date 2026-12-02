"""The plugin object QGIS loads.

Two things a person can see: the Mapit GIS Cloud dock, from a toolbar button and
Plugins > Mapit GIS (phase 1), and Plugins > Mapit GIS > About. The dock and
everything behind it are made the first time the person opens it, so nothing
reaches the credential store or the network before they ask (plan 7.1). It
opens as a window of its own, phone-sized over QGIS (the owner, 2026-09-30);
double-clicking its title bar docks it, and where it was is remembered.
initGui and unload may each be called more than once (Plugin Reloader calls
unload and then initGui), so both are written to be safe to repeat.

The request guard for Mapit layers (phase 2b, D50) is registered at load, before
any project is opened: it touches neither the network nor the credential store, and
it holds even the layers of a project opened before the dock.
"""

import os

from qgis.core import Qgis, QgsMessageLog
from qgis.PyQt.QtCore import QByteArray, Qt
from qgis.PyQt.QtGui import QIcon
from qgis.PyQt.QtWidgets import QAction, QMessageBox

from . import net
from .about import TITLE, about_text
from .ui import strings
from .ui.strings import say

MENU = "&Mapit GIS"
LOG_TAG = "Mapit GIS"
WINDOW_SIZE = (440, 680)  # about a phone's screen, like the apps' Mapit GIS Cloud screen
_FLOATING = "dock/floating"
_GEOMETRY = "dock/geometry"
_ICON = os.path.join(os.path.dirname(__file__), "icon.png")


def build_dock(parent, guard=None):
    """The dock and the session behind it, for the host set this QGIS uses (D23)."""
    from qgis.core import QgsApplication

    from .cloud.config import ConfigHolder
    from .cloud.lists import Lists
    from .cloud.session import AuthStore, ProfileLock, Session
    from .cloud.settings import Settings
    from .cloud.tasks import TaskRunner
    from .copies import Copies
    from .download import Downloads
    from .layers import Guard, LayerKeeper
    from .ui.dock import MapitCloudDock

    host_set, warning = net.select_host_set()
    if warning:
        QgsMessageLog.logMessage(warning, LOG_TAG, Qgis.MessageLevel.Warning)
    settings = Settings()
    runner = TaskRunner()
    config = ConfigHolder(host_set, settings)
    qgis_version = Qgis.version().split("-")[0]
    session = Session(host_set, config, settings, AuthStore(), ProfileLock(host_set.name), runner, net, qgis_version)
    copies = Copies(os.path.join(QgsApplication.qgisSettingsDirPath(), "mapit_gis", "copies.sqlite"))
    keeper = LayerKeeper(session, guard or Guard(host_set))
    dock = MapitCloudDock(session, Lists(session), runner, net, copies, Downloads(session, copies, runner), parent,
                          layers=keeper)
    keeper._notify = dock.layers_taken_off
    return dock


class MapitGisPlugin:
    def __init__(self, iface):
        self.iface = iface
        self._about_action = None
        self._cloud_action = None
        self._dock = None
        self._guard = None  # the request guard for Mapit layers (phase 2b, D50)
        self._settings = None  # the plugin's own QgsSettings, made when first needed

    def initGui(self):  # noqa: N802 (QGIS's name)
        if self._about_action is not None:
            return
        if self._guard is None:
            from .layers import Guard

            host_set, _warning = net.select_host_set()
            self._guard = Guard(host_set)
            self._guard.install()
        window = self.iface.mainWindow()
        cloud = QAction(QIcon(_ICON), say(strings.DOCK_TITLE), window)
        # Plugin-specific object names let people customise toolbars and menus
        # without colliding with another plugin (the cookbook's advice).
        cloud.setObjectName("mapitGisCloud")
        cloud.setCheckable(True)
        cloud.toggled.connect(self.show_dock)
        self.iface.addPluginToMenu(MENU, cloud)
        self.iface.addToolBarIcon(cloud)
        self._cloud_action = cloud

        about = QAction(QIcon(_ICON), "About Mapit GIS for QGIS", window)
        about.setObjectName("mapitGisAbout")
        about.triggered.connect(self.show_about)
        self.iface.addPluginToMenu(MENU, about)
        self._about_action = about

    def unload(self):
        if self._about_action is None:
            return
        if self._dock is not None:
            self._remember_place()
            keeper = getattr(self._dock, "layers", None)
            if keeper is not None:
                keeper.unload()  # the auth config goes with QGIS (D53)
            self.iface.removeDockWidget(self._dock)
            self._dock.deleteLater()
            self._dock = None
        self.iface.removeToolBarIcon(self._cloud_action)
        for action in (self._cloud_action, self._about_action):
            self.iface.removePluginMenu(MENU, action)
            action.deleteLater()
        self._cloud_action.toggled.disconnect(self.show_dock)
        self._about_action.triggered.disconnect(self.show_about)
        self._cloud_action = None
        self._about_action = None
        if self._guard is not None:
            self._guard.remove()
            self._guard = None

    def show_dock(self, visible=True):
        if visible and self._dock is None:
            self._dock = build_dock(self.iface.mainWindow(), self._guard)
            self._dock.visibilityChanged.connect(self._dock_visibility)
            self._place(self._dock)
        if self._dock is not None:
            self._dock.setVisible(visible)

    def _plugin_settings(self):
        if self._settings is None:
            from .cloud.settings import Settings

            self._settings = Settings()
        return self._settings

    def _place(self, dock):
        """A window of its own, unless the person docked it last time."""
        settings = self._plugin_settings()
        self.iface.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, dock)
        if settings.value(_FLOATING, "true") != "false":
            dock.setFloating(True)
            saved = settings.value(_GEOMETRY)
            if not (saved and dock.restoreGeometry(QByteArray.fromBase64(saved.encode("ascii")))):
                width, height = WINDOW_SIZE
                dock.resize(width, height)
                centre = self.iface.mainWindow().geometry().center()
                dock.move(centre.x() - width // 2, centre.y() - height // 2)
        dock.topLevelChanged.connect(lambda floating: settings.set_value(_FLOATING, "true" if floating else "false"))

    def _remember_place(self):
        if self._dock is not None and self._dock.isFloating():
            geometry = bytes(self._dock.saveGeometry().toBase64()).decode("ascii")
            self._plugin_settings().set_value(_GEOMETRY, geometry)

    def _dock_visibility(self, visible):
        if not visible:
            self._remember_place()
        if self._cloud_action is not None and self._cloud_action.isChecked() != visible:
            self._cloud_action.setChecked(visible)

    def show_about(self):
        QMessageBox.about(self.iface.mainWindow(), TITLE, about_text())
