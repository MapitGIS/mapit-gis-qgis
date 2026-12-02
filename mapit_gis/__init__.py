"""Mapit GIS for QGIS.

QGIS calls classFactory once when the plugin is enabled. Nothing else runs at
import time: no network, no settings, no tasks (QGIS issue 37655 is one reason
not to start work from here).
"""


def classFactory(iface):  # noqa: N802 (the name QGIS looks for)
    from .plugin import MapitGisPlugin

    return MapitGisPlugin(iface)
