"""The About text.

Kept apart from plugin.py and free of QGIS imports so the fast plain-Python
tests can check it on every push (docs/phase-0.md, D20). Plain text only: the
Plugin Repository forbids HTML in metadata, and the same words appear here.
"""

import configparser
from pathlib import Path

TITLE = "About Mapit GIS for QGIS"

_METADATA = Path(__file__).with_name("metadata.txt")


def plugin_version():
    parser = configparser.ConfigParser(interpolation=None)
    parser.read(_METADATA, encoding="utf-8")
    return parser.get("general", "version")


def about_text():
    return "\n\n".join(
        [
            f"Mapit GIS for QGIS {plugin_version()}",
            "Connects QGIS to Mapit GIS Cloud, the service behind the Mapit GIS field apps. "
            "Mapit GIS Cloud is built for teams. You need a Mapit GIS account; the plugin "
            "cannot create one. An account comes from accepting your organisation's invitation.",
            "This version signs you in, shows your organisation and its cloud projects "
            "in the Mapit GIS Cloud panel, downloads a copy of a project to view, and brings "
            "that copy up to date with your crew's changes and releases (Get the latest). A "
            "copy is read-only, and changes made to it are never sent. It sends none of your "
            "project data to Mapit GIS Cloud. Editing and sending changes stay switched off "
            "until Mapit enables them.",
            "Your session is kept in QGIS's own encrypted credential store. Like every "
            "credential in QGIS, other plugins running in the same QGIS can reach it, "
            "and QGIS's Network Logger shows the requests the plugin makes, so leave it "
            "out of screenshots.",
            "Questions and feedback: feedback@mapitgis.com",
        ]
    )
